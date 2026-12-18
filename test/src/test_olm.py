# *****************************************************************************
# Copyright (c) 2024 IBM Corporation and other Contributors.
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Eclipse Public License v1.0
# which accompanies this distribution, and is available at
# http://www.eclipse.org/legal/epl-v10.html
#
# *****************************************************************************

"""
Unit tests for the OLM subscription lifecycle: getPackageManifest, applySubscription,
getSubscription and deleteSubscription.

These tests mock up the DynamicClient and its resource APIs rather than use real
resources: relying on a live OpenShift server has proven problematic, and the OLM
processing on a cluster is slow (or impossible, without a cluster in a specific
state) to exercise for real. The mocking conventions follow test_olm_approvals.py.
"""

from contextlib import contextmanager

from unittest.mock import Mock, patch

from kubernetes.dynamic.exceptions import NotFoundError

from mas.devops import olm

SUBSCRIPTION_YAML = """
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: ibm-sls
  namespace: test-namespace
spec:
  channel: 3.x
  name: ibm-sls
  source: ibm-operator-catalog
  sourceNamespace: openshift-marketplace
"""


class ResourceList:
    """Minimal stand-in for a Kubernetes resource list, providing just .items."""

    def __init__(self, items):
        self.items = items


class ResponseSequence:
    """Stateful get response that yields each item in turn, then repeats the last.

    Used to simulate state transitions across the polling loops (for example a
    Subscription appearing only after applySubscription has created it).
    """

    def __init__(self, responses):
        self._responses = list(responses)

    def __call__(self):
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


def _notFoundError():
    """A NotFoundError constructible without a real API error.

    DynamicApiError's constructor reads .status/.reason/.body off its
    argument, so a Mock (whose auto-attributes supply them) is the cheapest
    stand-in for a real API error.
    """
    return NotFoundError(Mock())


def makeSubscription(
    name,
    namespace,
    package,
    approval=None,
    state=None,
    installedCSV=None,
    installPlanRef=None,
    installPlanGeneration=None,
    currentCSV=None,
    channel=None,
    sourceNamespace=None,
    conditions=None,
):
    """Build a mock Subscription with every attribute the code reads set explicitly.

    Mock auto-attributes are truthy, so attributes the implementation reads via
    getattr(..., default) must be assigned None explicitly for the default to
    apply (for example an unset spec.installPlanApproval must be None, not an
    auto-generated Mock).
    """
    subscription = Mock()
    subscription.metadata.name = name
    subscription.metadata.namespace = namespace
    subscription.spec.name = package
    subscription.spec.installPlanApproval = approval
    subscription.spec.channel = channel
    subscription.spec.sourceNamespace = sourceNamespace
    subscription.status.state = state
    subscription.status.installedCSV = installedCSV
    subscription.status.installPlanGeneration = installPlanGeneration
    subscription.status.currentCSV = currentCSV
    subscription.status.conditions = conditions
    if installPlanRef is None:
        subscription.status.installPlanRef = None
    else:
        ref = Mock()
        ref.name = installPlanRef
        subscription.status.installPlanRef = ref
    return subscription


def makePackageManifest(name, catalogSource="ibm-operator-catalog", defaultChannel="3.x-stable", packageName=None):
    """Build a mock PackageManifest with every attribute the code reads set explicitly."""
    manifest = Mock()
    manifest.metadata.name = name
    manifest.status.catalogSource = catalogSource
    manifest.status.defaultChannel = defaultChannel
    manifest.status.packageName = packageName if packageName is not None else name
    return manifest


def makeOwnerRef(kind, name):
    """Build a mock ownerReference with just .kind and .name."""
    ownerRef = Mock()
    ownerRef.kind = kind
    ownerRef.name = name
    return ownerRef


def makeInstallPlan(
    name,
    namespace,
    csvNames,
    phase,
    labels=None,
    ownerRefs=None,
    approved=None,
    created="2026-11-15T10:00:00Z",
    conditions=None,
):
    """Build a mock InstallPlan with every attribute the code reads set explicitly."""
    installPlan = Mock()
    installPlan.metadata.name = name
    installPlan.metadata.namespace = namespace
    installPlan.metadata.labels = labels
    installPlan.metadata.ownerReferences = ownerRefs if ownerRefs is not None else []
    installPlan.metadata.creationTimestamp = created
    installPlan.spec.clusterServiceVersionNames = csvNames
    installPlan.spec.approved = approved
    installPlan.status.phase = phase
    installPlan.status.conditions = conditions
    return installPlan


def _resolve(response, default):
    if response is None:
        return default
    if isinstance(response, ResponseSequence):
        return response()
    return response


def makeGetHandler(labelResponse=None, nameResponse=None, namespaceResponse=None, allResponse=None):
    """Build a Mock API get side effect dispatching on the query kwargs.

    label_selector queries return ResourceList(labelResponse), name queries
    return nameResponse, namespace listings return ResourceList(namespaceResponse)
    and kwargs-free (all namespaces) queries return ResourceList(allResponse).
    Each response may be a static value (None defaults to an empty list, or a
    truthy Mock for name queries) or a ResponseSequence for stateful responses.
    A name query response that is an Exception instance is raised instead of
    returned (used to simulate NotFoundError lookups).
    """

    def handler(*args, **kwargs):
        if "label_selector" in kwargs:
            return ResourceList(_resolve(labelResponse, []))
        if "name" in kwargs:
            result = _resolve(nameResponse, Mock())
            if isinstance(result, Exception):
                raise result
            return result
        if "namespace" in kwargs:
            return ResourceList(_resolve(namespaceResponse, []))
        return ResourceList(_resolve(allResponse, []))

    return handler


def buildDynClient(subscriptionHandler, installPlanHandler, packageManifestHandler=None):
    """Build a mock DynamicClient mapping Subscription, InstallPlan and PackageManifest kinds to mock APIs.

    Any other kind (CSVs during deleteSubscription, for example) maps to an API
    whose get answers every query with an empty list.

    Returns:
        tuple: (client, subscriptionAPI, installPlanAPI) where the APIs are
            Mocks whose get side effects are the supplied handlers. The
            PackageManifest API defaults to a handler answering name queries
            with NotFoundError (no manifest) unless one is supplied
    """
    client = Mock()
    subscriptionAPI = Mock()
    subscriptionAPI.get.side_effect = subscriptionHandler
    installPlanAPI = Mock()
    installPlanAPI.get.side_effect = installPlanHandler
    packageManifestAPI = Mock()
    if packageManifestHandler is not None:
        packageManifestAPI.get.side_effect = packageManifestHandler
    else:
        packageManifestAPI.get.side_effect = makeGetHandler(nameResponse=_notFoundError())

    def resourcesGet(**kwargs):
        apis = {
            ("operators.coreos.com/v1alpha1", "Subscription"): subscriptionAPI,
            ("operators.coreos.com/v1alpha1", "InstallPlan"): installPlanAPI,
            ("packages.operators.coreos.com/v1", "PackageManifest"): packageManifestAPI,
        }
        api = apis.get((kwargs.get("api_version"), kwargs.get("kind")))
        if api is None:
            api = Mock()
            api.get.side_effect = makeGetHandler()
        return api

    client.resources.get.side_effect = resourcesGet
    return client, subscriptionAPI, installPlanAPI


@contextmanager
def applySubscriptionIsolation():
    """Patch the cluster and template interactions around applySubscription.

    applySubscription itself is not mocked: namespace creation, OperatorGroup
    management, polling sleeps and Jinja2 template rendering are patched so that
    only the subscription lifecycle logic under test runs. Unlike the fixture in
    test_olm_approvals.py, getPackageManifest is NOT patched: these tests exercise
    the channel and catalog source detection against the mock PackageManifest API.
    """
    env = Mock()
    template = Mock()
    template.render.return_value = SUBSCRIPTION_YAML
    env.get_template.return_value = template

    with (
        patch("mas.devops.olm.createNamespace"),
        patch("mas.devops.olm.ensureOperatorGroupExists"),
        patch("mas.devops.olm.sleep"),
        patch("mas.devops.olm.Environment", return_value=env),
    ):
        yield env


SLS_LABEL = "operators.coreos.com/ibm-sls.test-namespace"
TRUSTSTORE_LABEL = "operators.coreos.com/ibm-truststore-mgr.test-namespace"


def test_get_manifest():
    manifest = makePackageManifest("ibm-sls", catalogSource="ibm-operator-catalog", defaultChannel="3.x-stable")
    client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(), makeGetHandler(nameResponse=manifest))

    result = olm.getPackageManifest(client, "ibm-sls")

    assert result is manifest
    assert result.metadata.name == "ibm-sls"
    assert result.status.catalogSource == "ibm-operator-catalog"
    assert result.status.defaultChannel == "3.x-stable"
    assert result.status.packageName == "ibm-sls"


def test_get_manifest_none():
    client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(), makeGetHandler(nameResponse=_notFoundError()))

    assert olm.getPackageManifest(client, "ibm-sls2") is None


def test_crud():
    namespace = "test-namespace"
    slsSubscription = makeSubscription(
        "ibm-sls", namespace, "ibm-sls", state="AtLatestKnown", installedCSV="ibm-sls.v3.8.0", channel="3.x", installPlanRef="install-plan-1"
    )
    truststoreSubscription = makeSubscription("ibm-truststore-mgr", namespace, "ibm-truststore-mgr", channel="1.x-stable")
    completePlan = makeInstallPlan(
        "install-plan-1",
        namespace,
        ["ibm-sls.v3.8.0"],
        "Complete",
        labels={SLS_LABEL: ""},
        ownerRefs=[makeOwnerRef("Subscription", "ibm-sls")],
    )
    manifest = makePackageManifest("ibm-sls", catalogSource="ibm-operator-catalog", defaultChannel="3.x-stable")

    # Subscriptions present in the namespace, keyed by label selector: the ibm-sls
    # subscription only appears once it has been applied, and the dependency
    # subscription OLM auto-creates alongside it is already present
    subscriptionsByLabel = {
        SLS_LABEL: [],
        TRUSTSTORE_LABEL: [truststoreSubscription],
    }
    # Name queries: applyResource's existence probe (NotFoundError -> create),
    # then the subscription wait loop
    nameQueries = ResponseSequence([_notFoundError(), slsSubscription])

    def subscriptionHandler(*args, **kwargs):
        if "label_selector" in kwargs:
            return ResourceList(subscriptionsByLabel.get(kwargs["label_selector"], []))
        if "name" in kwargs:
            result = nameQueries()
            if isinstance(result, Exception):
                raise result
            return result
        return ResourceList([])

    client, subscriptionAPI, _ = buildDynClient(
        subscriptionHandler,
        makeGetHandler(labelResponse=[completePlan]),
        makeGetHandler(nameResponse=manifest),
    )

    with applySubscriptionIsolation() as env:
        subscription = olm.applySubscription(client, namespace, "ibm-sls")

    assert subscription is slsSubscription
    assert subscription.metadata.name == "ibm-sls"
    assert subscription.metadata.namespace == namespace

    # The channel and catalog source are defaulted from the PackageManifest
    renderKwargs = env.get_template.return_value.render.call_args.kwargs
    assert renderKwargs["package_channel"] == "3.x-stable"
    assert renderKwargs["catalog_name"] == "ibm-operator-catalog"

    # No pre-existing subscription: the new subscription is created, not patched
    subscriptionAPI.create.assert_called_once()
    subscriptionAPI.patch.assert_not_called()

    # Simulate OLM having created the ibm-sls subscription (and its ibm-truststore-mgr
    # dependency) -- when we install the ibm-sls subscription OLM will automatically
    # create the ibm-truststore-mgr subscription, but when we delete the subscription,
    # OLM will not automatically remove the latter
    subscriptionsByLabel[SLS_LABEL] = [slsSubscription]

    subscriptionLookup1 = olm.getSubscription(client, namespace, "ibm-sls")
    subscriptionLookup2 = olm.getSubscription(client, namespace, "ibm-truststore-mgr")

    assert subscriptionLookup1 is slsSubscription
    assert subscriptionLookup1.metadata.namespace == namespace
    assert subscriptionLookup1.spec.channel == "3.x"
    assert subscriptionLookup2 is truststoreSubscription
    assert subscriptionLookup2.metadata.namespace == namespace
    assert subscriptionLookup2.spec.channel == "1.x-stable"

    # Delete both subscriptions, then simulate the deletions having taken effect
    olm.deleteSubscription(client, namespace, "ibm-sls")
    olm.deleteSubscription(client, namespace, "ibm-truststore-mgr")
    subscriptionsByLabel[SLS_LABEL] = []
    subscriptionsByLabel[TRUSTSTORE_LABEL] = []

    assert olm.getSubscription(client, namespace, "ibm-sls") is None
    assert olm.getSubscription(client, namespace, "ibm-truststore-mgr") is None


def test_crud_update_existing():
    namespace = "test-namespace"
    subscription = makeSubscription("ibm-sls", namespace, "ibm-sls", state="AtLatestKnown", installedCSV="ibm-sls.v3.8.0")
    completePlan = makeInstallPlan(
        "install-plan-1",
        namespace,
        ["ibm-sls.v3.8.0"],
        "Complete",
        labels={SLS_LABEL: ""},
        ownerRefs=[makeOwnerRef("Subscription", "ibm-sls")],
    )
    client, subscriptionAPI, _ = buildDynClient(
        makeGetHandler(labelResponse=[subscription], nameResponse=subscription),
        makeGetHandler(labelResponse=[completePlan]),
    )

    with applySubscriptionIsolation():
        result = olm.applySubscription(client, namespace, "ibm-sls", packageChannel="3.x", catalogSource="ibm-operator-catalog")

    assert result is subscription

    # The subscription already exists: it is patched, not created
    subscriptionAPI.patch.assert_called_once()
    subscriptionAPI.create.assert_not_called()


def test_crud_with_config():
    namespace = "test-namespace"
    # We don't need this, just want to test that it works
    testConfig = {"env": [{"name": "DUMMY_ENV_VAR", "value": "testing"}]}
    subscription = makeSubscription("ibm-sls", namespace, "ibm-sls", state="AtLatestKnown", installedCSV="ibm-sls.v3.8.0")
    completePlan = makeInstallPlan(
        "install-plan-1",
        namespace,
        ["ibm-sls.v3.8.0"],
        "Complete",
        labels={SLS_LABEL: ""},
        ownerRefs=[makeOwnerRef("Subscription", "ibm-sls")],
    )
    client, _, _ = buildDynClient(
        makeGetHandler(labelResponse=[subscription], nameResponse=subscription),
        makeGetHandler(labelResponse=[completePlan]),
    )

    with applySubscriptionIsolation() as env:
        result = olm.applySubscription(client, namespace, "ibm-sls", packageChannel="3.x", catalogSource="ibm-operator-catalog", config=testConfig)

    assert result is subscription
    renderKwargs = env.get_template.return_value.render.call_args.kwargs
    assert renderKwargs["subscription_config"] == testConfig


def test_crud_with_starting_csv():
    namespace = "test-namespace"
    subscription = makeSubscription("ibm-sls", namespace, "ibm-sls", state="AtLatestKnown", installedCSV="ibm-sls.v3.8.0")
    completePlan = makeInstallPlan(
        "install-plan-1",
        namespace,
        ["ibm-sls.v3.8.0"],
        "Complete",
        labels={SLS_LABEL: ""},
        ownerRefs=[makeOwnerRef("Subscription", "ibm-sls")],
    )
    client, _, _ = buildDynClient(
        makeGetHandler(labelResponse=[subscription], nameResponse=subscription),
        makeGetHandler(labelResponse=[completePlan]),
    )

    with applySubscriptionIsolation() as env:
        result = olm.applySubscription(client, namespace, "ibm-sls", packageChannel="3.x", catalogSource="ibm-operator-catalog", startingCSV="ibm-sls.v3.8.0")

    assert result is subscription
    renderKwargs = env.get_template.return_value.render.call_args.kwargs
    assert renderKwargs["starting_csv"] == "ibm-sls.v3.8.0"


def test_crud_with_manual_approval():
    """
    Test that when installPlanApproval is Manual without a startingCSV,
    applySubscription releases with the pending approval info instead of
    approving the InstallPlan itself.
    """
    namespace = "test-namespace"
    subscription = makeSubscription("ibm-sls", namespace, "ibm-sls", approval="Manual", state="UpgradePending")
    pendingPlan = makeInstallPlan(
        "install-plan-1",
        namespace,
        ["ibm-sls.v3.8.0"],
        "RequiresApproval",
        approved=False,
        labels={SLS_LABEL: ""},
        ownerRefs=[makeOwnerRef("Subscription", "ibm-sls")],
    )
    client, _, installPlanAPI = buildDynClient(
        makeGetHandler(labelResponse=[], nameResponse=ResponseSequence([_notFoundError(), subscription])),
        makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
    )

    with applySubscriptionIsolation() as env:
        result = olm.applySubscription(
            client,
            namespace,
            "ibm-sls",
            packageChannel="3.x",
            catalogSource="ibm-operator-catalog",
            installPlanApproval="Manual",
            onApprovalRequired="return",
        )

    assert isinstance(result, tuple)
    subscriptionResult, approvalInfo = result
    assert subscriptionResult is subscription
    assert approvalInfo["installPlan"] == "install-plan-1"

    # applySubscription never approves the InstallPlan itself
    installPlanAPI.patch.assert_not_called()

    renderKwargs = env.get_template.return_value.render.call_args.kwargs
    assert renderKwargs["install_plan_approval"] == "Manual"


def test_crud_with_manual_approval_and_starting_csv():
    """
    Test that when installPlanApproval is Manual and startingCSV is specified,
    applySubscription never approves the InstallPlan itself: it releases with
    the pending approval info, and only an out-of-band approval (via
    approveInstallPlan) allows the installation to proceed to the startingCSV.

    Note: With Manual approval and startingCSV, the subscription state will be
    "UpgradePending" after installation (indicating newer versions are available
    but require manual approval), not "AtLatestKnown".
    """
    namespace = "test-namespace"
    subscription = makeSubscription(
        "ibm-sls", namespace, "ibm-sls", approval="Manual", state="UpgradePending", installedCSV="ibm-sls.v3.8.0", currentCSV="ibm-sls.v3.8.0"
    )
    pendingPlan = makeInstallPlan(
        "install-plan-1",
        namespace,
        ["ibm-sls.v3.8.0"],
        "RequiresApproval",
        approved=False,
        labels={SLS_LABEL: ""},
        ownerRefs=[makeOwnerRef("Subscription", "ibm-sls")],
    )
    # Label queries: no existing subscription (create), then the applied
    # subscription (update on re-apply). Name queries: applyResource's existence
    # probe (NotFoundError -> create), the approval release path, then
    # applyResource's probe again (found -> patch) and the subscription wait loop
    labelQueries = ResponseSequence([[], [subscription]])
    nameQueries = ResponseSequence([_notFoundError(), subscription, subscription])
    client, _, installPlanAPI = buildDynClient(
        makeGetHandler(labelResponse=labelQueries, nameResponse=nameQueries),
        makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
    )

    with applySubscriptionIsolation():
        result = olm.applySubscription(
            client,
            namespace,
            "ibm-sls",
            packageChannel="3.x",
            catalogSource="ibm-operator-catalog",
            installPlanApproval="Manual",
            startingCSV="ibm-sls.v3.8.0",
            onApprovalRequired="return",
        )

    assert isinstance(result, tuple)
    subscriptionResult, approvalInfo = result
    assert subscriptionResult is subscription
    assert subscriptionResult.spec.installPlanApproval == "Manual"
    assert approvalInfo["installPlan"] == "install-plan-1"

    # applySubscription never approves the InstallPlan itself
    installPlanAPI.patch.assert_not_called()

    # Approve the InstallPlan out-of-band, then simulate OLM completing the
    # approved InstallPlan
    olm.approveInstallPlan(client, namespace, "install-plan-1")
    installPlanAPI.patch.assert_called_once()
    _, kwargs = installPlanAPI.patch.call_args
    assert kwargs["content_type"] == "application/merge-patch+json"
    # The minimal merge patch: the approval is in the patch body, not a
    # mutation of the fetched resource
    assert kwargs["body"] == {"spec": {"approved": True}}
    pendingPlan.status.phase = "Complete"

    # Re-apply with the default "wait" handling: the installation has proceeded
    # to the startingCSV without applySubscription approving anything itself
    with applySubscriptionIsolation():
        subscriptionResult = olm.applySubscription(
            client,
            namespace,
            "ibm-sls",
            packageChannel="3.x",
            catalogSource="ibm-operator-catalog",
            installPlanApproval="Manual",
            startingCSV="ibm-sls.v3.8.0",
        )

    assert not isinstance(subscriptionResult, tuple)
    assert subscriptionResult is subscription

    # Verify that the subscription reached UpgradePending state
    # UpgradePending indicates newer versions are available but require manual approval
    assert subscriptionResult.status.state == "UpgradePending"

    # Verify the installed CSV matches the startingCSV
    assert subscriptionResult.status.installedCSV == "ibm-sls.v3.8.0"
