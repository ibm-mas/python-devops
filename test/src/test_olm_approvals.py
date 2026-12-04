# *****************************************************************************
# Copyright (c) 2026 IBM Corporation and other Contributors.
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Eclipse Public License v1.0
# which accompanies this distribution, and is available at
# http://www.eclipse.org/legal/epl-v10.html
#
# *****************************************************************************

"""
Unit tests for the OLM manual approval primitives, approval handling modes and
namespace-level approval status.

These tests mock up the DynamicClient and its resource APIs rather than use
real resources: the code under test is polling loops around Kubernetes
resources, which are cheap to simulate and slow (or impossible, without a
cluster in a specific state) to exercise for real. The mocking conventions
follow test_olm_installplan_selection.py.
"""

from contextlib import contextmanager

import logging

import pytest
from unittest.mock import Mock, patch

from mas.devops.olm import (
    OLMException,
    OLMTimeoutError,
    approveInstallPlan,
    applySubscription,
    formatApproveCommands,
    formatInstallPlanApprovalCommand,
    formatInstallPlanApprovalNotice,
    formatUnconvergedSubscriptions,
    formatUtcTimestamp,
    getChannelHeadCSV,
    getClusterApprovalMode,
    getNamespaceApprovalStatus,
    getNamespaceConvergenceStatus,
    getPendingInstallPlan,
    getPendingInstallPlans,
    getSubscriptionApprovalMode,
    isApprovalRequired,
    resolveApprovalMode,
    resolveApprovalTimeout,
    waitForClusterConvergence,
    waitForInstallPlanComplete,
    waitForNamespaceApprovals,
    waitForSubscriptionConvergence,
    waitForSubscriptionResolution,
    waitForSubscriptionStable,
)
from kubernetes.dynamic.exceptions import NotFoundError

SUBSCRIPTION_YAML = """
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: test-operator
  namespace: test-namespace
spec:
  channel: stable
  name: test-operator
  source: test-catalog
  sourceNamespace: openshift-marketplace
"""


class ResourceList:
    """Minimal stand-in for a Kubernetes resource list, providing just .items."""

    def __init__(self, items):
        self.items = items


class ResponseSequence:
    """Stateful get response that yields each item in turn, then repeats the last.

    Used to simulate phase transitions across the polling loops (for example
    an InstallPlan moving from RequiresApproval to Complete).
    """

    def __init__(self, responses):
        self._responses = list(responses)

    def __call__(self):
        if len(self._responses) > 1:
            return self._responses.pop(0)
        return self._responses[0]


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


def _notFoundError():
    """A NotFoundError constructible without a real API error.

    DynamicApiError's constructor reads .status/.reason/.body off its
    argument, so a Mock (whose auto-attributes supply them) is the cheapest
    stand-in for a real API error.
    """
    return NotFoundError(Mock())


def makeCondition(conditionType, status, message=None):
    """Build a mock status condition with just .type, .status and .message."""
    condition = Mock()
    condition.type = conditionType
    condition.status = status
    condition.message = message
    return condition


def makePackageManifest(name, channels=None, catalogSource="test-catalog", defaultChannel="stable"):
    """Build a mock PackageManifest with every attribute the code reads set explicitly.

    channels is a dict of channel name -> currentCSV; the channel entries are
    built in insertion order.
    """
    manifest = Mock()
    manifest.metadata.name = name
    manifest.status.catalogSource = catalogSource
    manifest.status.defaultChannel = defaultChannel
    channelEntries = []
    for channelName, currentCSV in (channels or {}).items():
        entry = Mock()
        entry.name = channelName
        entry.currentCSV = currentCSV
        channelEntries.append(entry)
    manifest.status.channels = channelEntries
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
    returned (used to simulate NotFoundError on PackageManifest lookups).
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
        return apis.get((kwargs.get("api_version"), kwargs.get("kind")), Mock())

    client.resources.get.side_effect = resourcesGet
    return client, subscriptionAPI, installPlanAPI


def makeNamespaceMapHandler(namespaceMap=None, allResponse=None, nameResponse=None):
    """Build a Mock API get side effect dispatching namespace queries by the namespace's value.

    The cluster-wide mocks for waitForClusterConvergence: unlike
    makeGetHandler (one namespace-scoped response for every namespace
    query), a query scoped to namespace X returns namespaceMap[X], so
    several namespaces can coexist in one mock cluster. Cluster-wide
    (kwargs-free) queries return allResponse; name queries return
    nameResponse (raised instead when it is an Exception). Each response
    may be a static value or a ResponseSequence for stateful responses.
    """

    def handler(*args, **kwargs):
        if "label_selector" in kwargs:
            return ResourceList([])
        if "name" in kwargs:
            result = _resolve(nameResponse, Mock())
            if isinstance(result, Exception):
                raise result
            return result
        if "namespace" in kwargs:
            return ResourceList(_resolve((namespaceMap or {}).get(kwargs["namespace"]), []))
        return ResourceList(_resolve(allResponse, []))

    return handler


@contextmanager
def applySubscriptionIsolation():
    """Patch the cluster and template interactions around applySubscription.

    applySubscription itself is not mocked: namespace creation, OperatorGroup
    management, PackageManifest lookup, polling sleeps and Jinja2 template
    rendering are patched so that only the approval logic under test runs.
    Both packageChannel and catalogSource must be passed by tests using this
    fixture so that the PackageManifest is never consulted.
    """
    env = Mock()
    template = Mock()
    template.render.return_value = SUBSCRIPTION_YAML
    env.get_template.return_value = template

    with (
        patch("mas.devops.olm.createNamespace"),
        patch("mas.devops.olm.ensureOperatorGroupExists"),
        patch("mas.devops.olm.getPackageManifest", return_value=None),
        patch("mas.devops.olm.sleep"),
        patch("mas.devops.olm.Environment", return_value=env),
    ):
        yield env


class TestGetSubscriptionApprovalMode:
    """Tests for getSubscriptionApprovalMode."""

    def test_unset_install_plan_approval_defaults_to_automatic(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", approval=None)
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[subscription]), makeGetHandler())

        assert getSubscriptionApprovalMode(client, "test-namespace") == "Automatic"

    def test_explicit_manual_mode(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", approval="Manual")
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[subscription]), makeGetHandler())

        assert getSubscriptionApprovalMode(client, "test-namespace") == "Manual"

    def test_mixed_modes_reported_as_mixed(self, caplog):
        manual = makeSubscription("manual-operator", "test-namespace", "manual-operator", approval="Manual")
        automatic = makeSubscription("automatic-operator", "test-namespace", "automatic-operator", approval=None)
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[manual, automatic]), makeGetHandler())

        with caplog.at_level(logging.WARNING, logger="mas.devops.olm"):
            mode = getSubscriptionApprovalMode(client, "test-namespace")

        assert mode == "Mixed"
        assert "Mixed install plan approval modes" in caplog.text
        assert "manual-operator" in caplog.text
        assert "automatic-operator" in caplog.text

    def test_empty_namespace_returns_none(self):
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[]), makeGetHandler())

        assert getSubscriptionApprovalMode(client, "test-namespace") is None


class TestGetClusterApprovalMode:
    """Tests for getClusterApprovalMode (cluster-wide / prefix-scoped aggregation)."""

    def test_all_automatic_cluster(self):
        """Every subscription Automatic (unset installPlanApproval defaults to Automatic)."""
        subscriptions = [
            makeSubscription("sub1", "ns1", "pkg1", approval=None),
            makeSubscription("sub2", "ns2", "pkg2", approval="Automatic"),
        ]
        client, _, _ = buildDynClient(makeGetHandler(allResponse=subscriptions), makeGetHandler())

        status = getClusterApprovalMode(client)

        assert status["approvalMode"] == "Automatic"
        assert status["counts"] == {"Automatic": 2}
        assert status["subscriptions"] == 2
        assert status["namespaces"] == ["ns1", "ns2"]

    def test_all_manual_cluster(self):
        subscriptions = [
            makeSubscription("sub1", "ns1", "pkg1", approval="Manual"),
            makeSubscription("sub2", "ns2", "pkg2", approval="Manual"),
        ]
        client, _, _ = buildDynClient(makeGetHandler(allResponse=subscriptions), makeGetHandler())

        status = getClusterApprovalMode(client)

        assert status["approvalMode"] == "Manual"
        assert status["counts"] == {"Manual": 2}

    def test_mixed_cluster_reported_with_counts(self):
        """Both modes present aggregates to Mixed with per-mode counts."""
        subscriptions = [
            makeSubscription("sub1", "ns1", "pkg1", approval=None),
            makeSubscription("sub2", "ns1", "pkg2", approval="Manual"),
            makeSubscription("sub3", "ns2", "pkg3", approval="Manual"),
        ]
        client, _, _ = buildDynClient(makeGetHandler(allResponse=subscriptions), makeGetHandler())

        status = getClusterApprovalMode(client)

        assert status["approvalMode"] == "Mixed"
        assert status["counts"] == {"Automatic": 1, "Manual": 2}
        assert status["subscriptions"] == 3

    def test_namespace_prefix_restricts_the_scope(self):
        """With a prefix only matching namespaces are inspected; the rest are ignored."""
        subscriptions = [
            makeSubscription("core", "mas-inst1-core", "ibm-mas", approval="Manual"),
            makeSubscription("app", "mas-inst1-manage", "ibm-mas-manage", approval=None),
            makeSubscription("dep", "ibm-sls", "ibm-sls", approval="Manual"),
        ]
        client, _, _ = buildDynClient(makeGetHandler(allResponse=subscriptions), makeGetHandler())

        status = getClusterApprovalMode(client, namespacePrefix="mas-inst1-")

        assert status["approvalMode"] == "Mixed"
        assert status["counts"] == {"Automatic": 1, "Manual": 1}
        assert status["subscriptions"] == 2
        assert status["namespaces"] == ["mas-inst1-core", "mas-inst1-manage"]

    def test_no_subscriptions_in_scope_returns_none(self):
        """A prefix matching nothing reports approvalMode None (nothing in scope)."""
        subscriptions = [makeSubscription("dep", "ibm-sls", "ibm-sls", approval="Manual")]
        client, _, _ = buildDynClient(makeGetHandler(allResponse=subscriptions), makeGetHandler())

        assert getClusterApprovalMode(client)["approvalMode"] == "Manual"
        assert getClusterApprovalMode(client, namespacePrefix="mas-inst1-")["approvalMode"] is None

    def test_empty_cluster_returns_none(self):
        client, _, _ = buildDynClient(makeGetHandler(allResponse=[]), makeGetHandler())

        status = getClusterApprovalMode(client)

        assert status["approvalMode"] is None
        assert status["counts"] == {}
        assert status["namespaces"] == []
        assert status["subscriptions"] == 0


class TestGetPendingInstallPlans:
    """Tests for getPendingInstallPlans."""

    def test_filters_to_requires_approval_and_enriches_via_owner_references(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v1.0.0", "test-operator.v2.0.0"],
            "RequiresApproval",
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        complete = makeInstallPlan("install-plan-complete", "test-namespace", ["test-operator.v0.9.0"], "Complete")
        installing = makeInstallPlan("install-plan-installing", "test-namespace", ["test-operator.v3.0.0"], "Installing")

        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending, complete, installing]),
        )

        approvals = getPendingInstallPlans(client, "test-namespace")

        assert len(approvals) == 1
        assert approvals[0] == {
            "installPlan": "install-plan-pending",
            "namespace": "test-namespace",
            "subscription": "test-operator",
            "package": "test-operator",
            "csvNames": ["test-operator.v1.0.0", "test-operator.v2.0.0"],
            "currentCSV": "test-operator.v1.0.0",
            "targetCSV": "test-operator.v2.0.0",
            "created": "2026-11-15T10:00:00Z",
        }

    def test_resolves_subscription_via_label_fallback(self):
        # The InstallPlan has no ownerReferences but carries the OLM label;
        # the Subscription is matched by its spec.name (package) rather than
        # its resource name
        subscription = makeSubscription("test-operator-sub", "test-namespace", "test-operator")
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
        )

        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending]),
        )

        approvals = getPendingInstallPlans(client, "test-namespace")

        assert len(approvals) == 1
        assert approvals[0]["subscription"] == "test-operator-sub"
        assert approvals[0]["package"] == "test-operator"

    def test_label_fallback_skips_non_matching_labels(self):
        # A plan resolving a dependency graph can carry more than one
        # operators.coreos.com label: the fallback must skip a label that
        # does not parse for this namespace rather than stop at the first
        # one it encounters
        subscription = makeSubscription("test-operator-sub", "test-namespace", "test-operator")
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            labels={
                "operators.coreos.com/other-package.other-namespace": "",
                "operators.coreos.com/test-operator.test-namespace": "",
            },
        )

        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending]),
        )

        approvals = getPendingInstallPlans(client, "test-namespace")

        assert len(approvals) == 1
        assert approvals[0]["subscription"] == "test-operator-sub"
        assert approvals[0]["package"] == "test-operator"

    def test_aggregates_across_namespaces_and_caches_subscription_lists(self):
        subscriptionA = makeSubscription("sub-a", "namespace-a", "package-a", installedCSV="package-a.v1.0.0")
        subscriptionB = makeSubscription("sub-b", "namespace-b", "package-b", installedCSV="package-b.v1.0.0")
        planA = makeInstallPlan("plan-a", "namespace-a", ["package-a.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "sub-a")])
        planB1 = makeInstallPlan("plan-b1", "namespace-b", ["package-b.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "sub-b")])
        planB2 = makeInstallPlan("plan-b2", "namespace-b", ["package-b.v3.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "sub-b")])
        planBComplete = makeInstallPlan("plan-b-complete", "namespace-b", ["package-b.v1.0.0"], "Complete")

        subscriptionCalls = []

        def subscriptionHandler(*args, **kwargs):
            subscriptionCalls.append(kwargs.get("namespace"))
            byNamespace = {"namespace-a": [subscriptionA], "namespace-b": [subscriptionB]}
            return ResourceList(byNamespace.get(kwargs.get("namespace"), []))

        def installPlanHandler(*args, **kwargs):
            return ResourceList([planA, planBComplete, planB1, planB2])

        client, _, _ = buildDynClient(subscriptionHandler, installPlanHandler)

        approvals = getPendingInstallPlans(client)

        assert {info["installPlan"] for info in approvals} == {"plan-a", "plan-b1", "plan-b2"}
        assert {info["namespace"] for info in approvals} == {"namespace-a", "namespace-b"}
        assert {info["subscription"] for info in approvals} == {"sub-a", "sub-b"}
        # One Subscription list per namespace despite two pending InstallPlans in namespace-b
        assert sorted(subscriptionCalls) == ["namespace-a", "namespace-b"]


class TestGetPendingInstallPlan:
    """Tests for getPendingInstallPlan."""

    def test_found_via_label_selector(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", installedCSV="test-operator.v1.0.0")
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
        )

        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription]),
            makeGetHandler(labelResponse=[pending]),
        )

        approvalInfo = getPendingInstallPlan(client, "test-namespace", "test-operator")

        assert approvalInfo is not None
        assert approvalInfo["installPlan"] == "install-plan-pending"
        assert approvalInfo["subscription"] == "test-operator"
        assert approvalInfo["currentCSV"] == "test-operator.v1.0.0"
        assert approvalInfo["targetCSV"] == "test-operator.v2.0.0"

    def test_found_via_owner_reference_fallback(self):
        # The label selector only returns a Complete InstallPlan; the pending
        # one is owned by the Subscription and found via the namespace listing
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator")
        completeViaLabel = makeInstallPlan(
            "install-plan-complete",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Complete",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
        )
        pendingOwned = makeInstallPlan(
            "install-plan-owned",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )

        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription]),
            makeGetHandler(labelResponse=[completeViaLabel], namespaceResponse=[pendingOwned, completeViaLabel]),
        )

        approvalInfo = getPendingInstallPlan(client, "test-namespace", "test-operator")

        assert approvalInfo is not None
        assert approvalInfo["installPlan"] == "install-plan-owned"

    def test_returns_none_when_no_subscription(self):
        client, _, _ = buildDynClient(makeGetHandler(labelResponse=[]), makeGetHandler())

        assert getPendingInstallPlan(client, "test-namespace", "test-operator") is None

    def test_returns_none_when_nothing_pending(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator")
        complete = makeInstallPlan(
            "install-plan-complete",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Complete",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
        )

        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription]),
            makeGetHandler(labelResponse=[complete], namespaceResponse=[complete]),
        )

        assert getPendingInstallPlan(client, "test-namespace", "test-operator") is None


class TestApproveInstallPlan:
    """Tests for approveInstallPlan."""

    def test_approves_via_merge_patch(self):
        pending = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.0.0"], "RequiresApproval", approved=False)
        client, _, installPlanAPI = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=pending))

        result = approveInstallPlan(client, "test-namespace", "install-plan-1")

        assert result is installPlanAPI.patch.return_value
        installPlanAPI.patch.assert_called_once()
        _, kwargs = installPlanAPI.patch.call_args
        assert kwargs["name"] == "install-plan-1"
        assert kwargs["namespace"] == "test-namespace"
        assert kwargs["content_type"] == "application/merge-patch+json"
        # The minimal merge patch, the same shape as formatInstallPlanApprovalCommand
        # generates for the human-facing oc command: no resourceVersion or status
        # carried from the fetched resource
        assert kwargs["body"] == {"spec": {"approved": True}}

    def test_noop_when_already_approved(self):
        approved = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.0.0"], "RequiresApproval", approved=True)
        client, _, installPlanAPI = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=approved))

        result = approveInstallPlan(client, "test-namespace", "install-plan-1")

        assert result is approved
        installPlanAPI.patch.assert_not_called()

    def test_noop_when_complete(self):
        complete = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.0.0"], "Complete")
        client, _, installPlanAPI = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=complete))

        result = approveInstallPlan(client, "test-namespace", "install-plan-1")

        assert result is complete
        installPlanAPI.patch.assert_not_called()

    def test_raises_when_failed(self):
        failed = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Failed",
            conditions=[{"type": "InstallationFailed", "message": "component failed to install"}],
        )
        client, _, installPlanAPI = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=failed))

        with pytest.raises(OLMException) as excinfo:
            approveInstallPlan(client, "test-namespace", "install-plan-1")

        assert "has failed and cannot be approved" in str(excinfo.value)
        assert "component failed to install" in str(excinfo.value)
        installPlanAPI.patch.assert_not_called()


class TestWaitForInstallPlanComplete:
    """Tests for waitForInstallPlanComplete."""

    def test_waits_until_complete(self):
        pending = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.0.0"], "RequiresApproval")
        complete = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.0.0"], "Complete")
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=ResponseSequence([pending, complete])))

        with patch("mas.devops.olm.sleep"):
            result = waitForInstallPlanComplete(client, "test-namespace", "install-plan-1", timeout=60, pollInterval=1)

        assert result is complete

    def test_raises_when_failed(self):
        failed = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Failed",
            conditions=[{"type": "InstallationFailed", "message": "component failed to install"}],
        )
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=failed))

        with pytest.raises(OLMException) as excinfo:
            waitForInstallPlanComplete(client, "test-namespace", "install-plan-1")

        assert "has failed" in str(excinfo.value)
        assert "component failed to install" in str(excinfo.value)

    def test_raises_olm_timeout_error_on_expiry(self):
        installing = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.0.0"], "Installing")
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(nameResponse=installing))

        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0, 500]):
            with pytest.raises(OLMTimeoutError):
                waitForInstallPlanComplete(client, "test-namespace", "install-plan-1", timeout=300, pollInterval=1)


class TestWaitForSubscriptionStable:
    """Tests for waitForSubscriptionStable."""

    def test_returns_when_at_latest_known(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", state="AtLatestKnown")
        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription),
            makeGetHandler(),
        )

        result = waitForSubscriptionStable(client, "test-namespace", "test-operator", timeout=60)

        assert result is subscription

    def test_returns_when_upgrade_pending_matches_target_csv(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", state="UpgradePending", installedCSV="test-operator.v1.0.0")
        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription),
            makeGetHandler(),
        )

        result = waitForSubscriptionStable(client, "test-namespace", "test-operator", timeout=60, targetCSV="test-operator.v1.0.0")

        assert result is subscription

    def test_raises_olm_timeout_error_on_expiry(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", state="UpgradePending", installedCSV="test-operator.v0.9.0")
        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription),
            makeGetHandler(),
        )

        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0, 500]):
            with pytest.raises(OLMTimeoutError):
                waitForSubscriptionStable(client, "test-namespace", "test-operator", timeout=300, targetCSV="test-operator.v1.0.0")

    def test_raises_when_no_subscription(self):
        client, _, _ = buildDynClient(makeGetHandler(labelResponse=[]), makeGetHandler())

        with pytest.raises(OLMException, match="No subscription found"):
            waitForSubscriptionStable(client, "test-namespace", "test-operator")


class TestGetChannelHeadCSV:
    """Tests for getChannelHeadCSV."""

    def test_returns_the_channel_current_csv(self):
        manifest = makePackageManifest("test-operator", channels={"stable": "test-operator.v2.0.0", "v1": "test-operator.v1.9.0"})
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(), makeGetHandler(nameResponse=manifest))

        assert getChannelHeadCSV(client, "test-operator", "stable") == "test-operator.v2.0.0"
        assert getChannelHeadCSV(client, "test-operator", "v1") == "test-operator.v1.9.0"

    def test_missing_manifest_returns_none(self):
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(), makeGetHandler(nameResponse=_notFoundError()))

        assert getChannelHeadCSV(client, "test-operator", "stable") is None

    def test_missing_channel_returns_none(self):
        manifest = makePackageManifest("test-operator", channels={"stable": "test-operator.v2.0.0"})
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(), makeGetHandler(nameResponse=manifest))

        assert getChannelHeadCSV(client, "test-operator", "beta") is None


class TestGetNamespaceConvergenceStatus:
    """Tests for getNamespaceConvergenceStatus."""

    def _manifestHandler(self, channels):
        return makeGetHandler(nameResponse=makePackageManifest("test-operator", channels=channels))

    def test_converged_namespace(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", state="AtLatestKnown", installedCSV="test-operator.v2.0.0", channel="stable"
        )
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler({"stable": "test-operator.v2.0.0"})
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["converged"] is True
        assert status["blocking"] is False
        assert len(status["subscriptions"]) == 1
        entry = status["subscriptions"][0]
        assert entry["converged"] is True
        assert entry["skipped"] is False
        assert entry["targetCSV"] == "test-operator.v2.0.0"
        assert entry["installedCSV"] == "test-operator.v2.0.0"
        assert entry["resolutionError"] is None

    def test_subscription_behind_channel_head(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", state="UpgradePending", installedCSV="test-operator.v1.9.0", channel="stable"
        )
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler({"stable": "test-operator.v2.0.0"})
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["converged"] is False
        assert status["subscriptions"][0]["converged"] is False

    def test_fresh_subscription_with_no_installed_csv_is_unconverged(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable")
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler({"stable": "test-operator.v2.0.0"})
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["converged"] is False
        assert status["subscriptions"][0]["installedCSV"] is None

    def test_missing_manifest_skips_instead_of_blocking(self, caplog):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable")
        # No manifest handler: the default answers name queries with NotFoundError
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[subscription]), makeGetHandler())

        with caplog.at_level(logging.WARNING, logger="mas.devops.olm"):
            status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["converged"] is True
        entry = status["subscriptions"][0]
        assert entry["skipped"] is True
        assert entry["converged"] is None
        assert "no PackageManifest for package 'test-operator'" in entry["skipReason"]
        assert "Cannot determine the channel head" in caplog.text

    def test_missing_channel_skips_instead_of_blocking(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="beta")
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler({"stable": "test-operator.v2.0.0"})
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["converged"] is True
        assert status["subscriptions"][0]["skipped"] is True

    def test_resolution_failed_condition_is_surfaced(self):
        conditions = [makeCondition("ResolutionFailed", "True", "constraints not satisfiable")]
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable", conditions=conditions)
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler({"stable": "test-operator.v2.0.0"})
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["subscriptions"][0]["resolutionError"] == "constraints not satisfiable"

    def test_resolution_failed_condition_ignored_when_not_true(self):
        conditions = [makeCondition("ResolutionFailed", "False")]
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable", conditions=conditions)
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler({"stable": "test-operator.v2.0.0"})
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["subscriptions"][0]["resolutionError"] is None

    def test_failed_install_plan_of_unconverged_subscription_is_listed(self):
        subscription = makeSubscription(
            "test-operator",
            "test-namespace",
            "test-operator",
            state="UpgradePending",
            installedCSV="test-operator.v1.9.0",
            installPlanRef="install-plan-1",
            channel="stable",
        )
        failedPlan = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "Failed")
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[failedPlan]),
            self._manifestHandler({"stable": "test-operator.v2.0.0"}),
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["failedInstallPlans"] == ["install-plan-1"]

    def test_converged_subscription_with_lingering_resolution_error(self):
        """A Subscription that has reached its channel head may still carry a ResolutionFailed condition.

        This is the production shape that killed manual upgrades: after a
        manual plan is applied OLM updates installedCSV to the channel head,
        but the namespace-level resolver keeps reporting
        constraints-not-satisfiable until the replaced CSV is
        garbage-collected. The wait keys on convergence alone, so the
        condition is simply carried in the status as a diagnostic.
        """
        conditions = [makeCondition("ResolutionFailed", "True", "constraints not satisfiable")]
        subscription = makeSubscription(
            "test-operator",
            "test-namespace",
            "test-operator",
            state="AtLatestKnown",
            installedCSV="test-operator.v2.0.0",
            installPlanRef="install-plan-1",
            channel="stable",
            conditions=conditions,
        )
        completedPlan = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "Completed")
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[completedPlan]),
            self._manifestHandler({"stable": "test-operator.v2.0.0"}),
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["converged"] is True
        assert status["subscriptions"][0]["resolutionError"] == "constraints not satisfiable"

    def test_pending_approval_info_is_included_unchanged(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable")
        pendingPlan = makeInstallPlan(
            "install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pendingPlan]),
            self._manifestHandler({"stable": "test-operator.v2.0.0"}),
        )

        status = getNamespaceConvergenceStatus(client, "test-namespace")

        assert status["blocking"] is True
        assert status["pendingApprovals"][0]["installPlan"] == "install-plan-1"


class TestWaitForSubscriptionConvergence:
    """Tests for waitForSubscriptionConvergence."""

    def _manifestHandler(self, channels={"stable": "test-operator.v2.0.0"}):
        return makeGetHandler(nameResponse=makePackageManifest("test-operator", channels=channels))

    def _convergedSubscription(self):
        return makeSubscription(
            "test-operator", "test-namespace", "test-operator", state="AtLatestKnown", installedCSV="test-operator.v2.0.0", channel="stable"
        )

    def _unconvergedSubscription(self):
        return makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable")

    def test_returns_immediately_when_already_converged(self):
        client, subscriptionAPI, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[self._convergedSubscription()]), makeGetHandler(), self._manifestHandler()
        )

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=60, pollInterval=1)

        mockSleep.assert_not_called()
        assert subscriptionAPI.get.call_count == 1
        assert status["converged"] is True

    def test_waits_until_subscription_reaches_channel_head(self):
        client, subscriptionAPI, _ = buildDynClient(
            makeGetHandler(namespaceResponse=ResponseSequence([[self._unconvergedSubscription()], [self._convergedSubscription()]])),
            makeGetHandler(),
            self._manifestHandler(),
        )

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=60, pollInterval=1)

        assert subscriptionAPI.get.call_count == 2
        mockSleep.assert_called_once()
        assert status["converged"] is True

    def test_timeout_names_unconverged_subscriptions(self):
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[self._unconvergedSubscription()]), makeGetHandler(), self._manifestHandler())

        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0, 700]):
            with pytest.raises(OLMTimeoutError) as excinfo:
                waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        message = str(excinfo.value)
        assert "test-operator: (not installed) -> test-operator.v2.0.0" in message

    def test_resolution_error_keeps_waiting_and_is_reported_at_timeout(self):
        """A ResolutionFailed condition is diagnostic, not a fail-fast trigger.

        OLM's namespace-level resolver sets the condition on every
        Subscription in a namespace whose resolution fails, transiently or
        permanently -- distinguishing the two by shape means chasing OLM
        internals that change between versions. The wait keys on convergence
        alone: it keeps polling, and the condition is reported at the
        deadline.
        """
        conditions = [makeCondition("ResolutionFailed", "True", "constraints not satisfiable")]
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable", conditions=conditions)
        client, subscriptionAPI, _ = buildDynClient(makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(), self._manifestHandler())

        # Two polls below the timeout (the wait survived the condition), the
        # third past it
        with patch("mas.devops.olm.sleep") as mockSleep, patch("mas.devops.olm.time", side_effect=[0, 10, 20, 700]):
            with pytest.raises(OLMTimeoutError) as excinfo:
                waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        message = str(excinfo.value)
        assert "test-operator: (not installed) -> test-operator.v2.0.0" in message
        assert "resolution error: constraints not satisfiable" in message
        mockSleep.assert_called()
        assert subscriptionAPI.get.call_count == 3

    def test_transient_resolution_error_with_pending_plan_keeps_waiting(self):
        """A ResolutionFailed condition on a Subscription with a pending install plan keeps waiting.

        While an upgrade install plan awaits (manual) approval OLM's resolver
        reports "constraints not satisfiable ... clusterserviceversion X
        exists and is not referenced by a subscription" -- the old CSV is
        installed and the Subscription now requires the new one. That is the
        transition in progress, not a breakage: the wait keys on convergence
        and polls until the (approved) Subscription reaches its channel
        head.
        """
        conditions = [
            makeCondition(
                "ResolutionFailed",
                "True",
                "constraints not satisfiable: clusterserviceversion test-operator.v1.0.0 exists and is not referenced by a subscription",
            )
        ]
        transient = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable", conditions=conditions)
        pendingPlan = makeInstallPlan(
            "install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        client, subscriptionAPI, _ = buildDynClient(
            makeGetHandler(namespaceResponse=ResponseSequence([[transient], [self._convergedSubscription()]])),
            makeGetHandler(namespaceResponse=ResponseSequence([[pendingPlan], []])),
            self._manifestHandler(),
        )

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        # The transient condition did not fail the wait: it polled until the
        # (approved) subscription reached its channel head
        mockSleep.assert_called_once()
        assert subscriptionAPI.get.call_count == 2
        assert status["converged"] is True

    def test_transient_resolution_error_after_approval_keeps_waiting(self):
        """The ResolutionFailed transient outlives the approval itself.

        The moment a plan is approved it leaves RequiresApproval, but OLM
        keeps the ResolutionFailed condition until the plan has finished
        applying (new CSV created, old CSV garbage-collected, installedCSV
        updated) -- minutes, not seconds, for a large operator. Since the
        wait keys on convergence rather than on classifying the condition,
        every manual upgrade survives this window.
        """
        conditions = [
            makeCondition(
                "ResolutionFailed",
                "True",
                "constraints not satisfiable: clusterserviceversion test-operator.v1.9.0 exists and is not referenced by a subscription",
            )
        ]
        transient = makeSubscription(
            "test-operator",
            "test-namespace",
            "test-operator",
            state="UpgradePending",
            installedCSV="test-operator.v1.9.0",
            installPlanRef="install-plan-1",
            channel="stable",
            conditions=conditions,
        )
        # Approved and applied (or applying): no longer RequiresApproval, so
        # the pending-approval suppression alone does not cover this state
        applyingPlan = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "Completed")
        client, subscriptionAPI, _ = buildDynClient(
            makeGetHandler(namespaceResponse=ResponseSequence([[transient], [self._convergedSubscription()]])),
            makeGetHandler(namespaceResponse=[applyingPlan]),
            self._manifestHandler(),
        )

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        mockSleep.assert_called_once()
        assert subscriptionAPI.get.call_count == 2
        assert status["converged"] is True

    def test_stale_plan_resolution_error_keeps_waiting(self):
        """A ResolutionFailed condition with a stale referenced plan is not fatal either.

        The referenced Completed plan belongs to the previous install (its
        CSVs do not include the channel head), so nothing visible is
        carrying the Subscription forward -- under the old shape-matching
        fail-fast this shape was fatal. The wait keys on convergence alone:
        it keeps polling (the deadline still bounds a genuinely wedged
        state).
        """
        conditions = [makeCondition("ResolutionFailed", "True", "constraints not satisfiable")]
        subscription = makeSubscription(
            "test-operator",
            "test-namespace",
            "test-operator",
            state="UpgradePending",
            installedCSV="test-operator.v1.9.0",
            installPlanRef="install-plan-1",
            channel="stable",
            conditions=conditions,
        )
        stalePlan = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v1.9.0"], "Completed")
        client, subscriptionAPI, _ = buildDynClient(
            makeGetHandler(namespaceResponse=ResponseSequence([[subscription], [self._convergedSubscription()]])),
            makeGetHandler(namespaceResponse=[stalePlan]),
            self._manifestHandler(),
        )

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        mockSleep.assert_called_once()
        assert subscriptionAPI.get.call_count == 2
        assert status["converged"] is True

    def test_converged_subscription_with_lingering_resolution_error_succeeds(self):
        """The production shape: converged, but the resolver still reports a failure.

        After a manual plan is applied OLM updates installedCSV to the
        channel head, but the namespace-level resolver keeps reporting
        constraints-not-satisfiable until the replaced CSV is
        garbage-collected. The wait condition is the convergence itself, so
        the wait succeeds immediately -- the lingering condition is not
        even looked at.
        """
        conditions = [
            makeCondition(
                "ResolutionFailed",
                "True",
                "constraints not satisfiable: clusterserviceversion test-operator.v1.9.0 exists and is not referenced by a subscription",
            )
        ]
        converged = makeSubscription(
            "test-operator",
            "test-namespace",
            "test-operator",
            state="AtLatestKnown",
            installedCSV="test-operator.v2.0.0",
            installPlanRef="install-plan-1",
            channel="stable",
            conditions=conditions,
        )
        completedPlan = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "Completed")
        client, subscriptionAPI, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[converged]),
            makeGetHandler(namespaceResponse=[completedPlan]),
            self._manifestHandler(),
        )

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        mockSleep.assert_not_called()
        assert subscriptionAPI.get.call_count == 1
        assert status["converged"] is True

    def test_failed_install_plan_fails_fast(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", channel="stable", installPlanRef="install-plan-1")
        failedPlan = makeInstallPlan("install-plan-1", "test-namespace", ["test-operator.v2.0.0"], "Failed")
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(namespaceResponse=[failedPlan]), self._manifestHandler())

        with patch("mas.devops.olm.sleep") as mockSleep:
            with pytest.raises(OLMException, match="have Failed in namespace test-namespace"):
                waitForSubscriptionConvergence(client, "test-namespace", timeout=600, pollInterval=1)

        mockSleep.assert_not_called()

    def test_skipped_subscriptions_do_not_block(self):
        # No manifest handler: the subscription cannot resolve a target and is skipped
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[self._unconvergedSubscription()]), makeGetHandler())

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=60, pollInterval=1)

        mockSleep.assert_not_called()
        assert status["converged"] is True
        assert status["subscriptions"][0]["skipped"] is True

    def test_on_pending_invoked_once_per_poll(self):
        client, _, _ = buildDynClient(
            makeGetHandler(
                namespaceResponse=ResponseSequence([[self._unconvergedSubscription()], [self._unconvergedSubscription()], [self._convergedSubscription()]])
            ),
            makeGetHandler(),
            self._manifestHandler(),
        )
        calls = []

        def onPending(status, pollCount):
            calls.append(pollCount)
            return True

        with patch("mas.devops.olm.sleep"):
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=60, pollInterval=1, onPending=onPending)

        # Invoked with the 1-based poll number on every unconverged poll; the
        # converged poll that ends the wait does not invoke it
        assert calls == [1, 2]
        assert status["converged"] is True

    def test_on_pending_returning_false_aborts(self):
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[self._unconvergedSubscription()]), makeGetHandler(), self._manifestHandler())

        with patch("mas.devops.olm.sleep") as mockSleep:
            status = waitForSubscriptionConvergence(client, "test-namespace", timeout=60, pollInterval=1, onPending=lambda status, pollCount: False)

        mockSleep.assert_not_called()
        assert status["converged"] is False


class TestWaitForSubscriptionResolution:
    """Tests for waitForSubscriptionResolution."""

    def test_settles_after_quiet_polls(self):
        settled = makeSubscription(
            "test-operator",
            "test-namespace",
            "test-operator",
            state="AtLatestKnown",
            installPlanRef="install-plan-1",
            installPlanGeneration=3,
        )
        client, subscriptionAPI, _ = buildDynClient(makeGetHandler(namespaceResponse=[settled]), makeGetHandler())

        with patch("mas.devops.olm.sleep") as mockSleep:
            waitForSubscriptionResolution(client, "test-namespace", timeout=60, pollInterval=1, quietPolls=4)

        # Four identical snapshots conclude the settle
        assert subscriptionAPI.get.call_count == 4
        assert mockSleep.call_count == 3

    def test_keeps_polling_while_statuses_churn(self):
        calls = []

        def churningThenStableHandler(*args, **kwargs):
            if "namespace" in kwargs:
                generation = len(calls)
                calls.append(1)
                # The first two polls churn (OLM resolving a channel change:
                # installPlanGeneration bumps and the ref is replaced), then
                # the status is stable
                if generation < 2:
                    subscription = makeSubscription(
                        "test-operator",
                        "test-namespace",
                        "test-operator",
                        state="UpgradePending",
                        installPlanRef=f"install-plan-{generation}",
                        installPlanGeneration=generation,
                    )
                else:
                    subscription = makeSubscription(
                        "test-operator",
                        "test-namespace",
                        "test-operator",
                        state="UpgradePending",
                        installPlanRef="install-plan-final",
                        installPlanGeneration=2,
                    )
                return ResourceList([subscription])
            return ResourceList([])

        client, subscriptionAPI, _ = buildDynClient(churningThenStableHandler, makeGetHandler())

        with patch("mas.devops.olm.sleep"):
            waitForSubscriptionResolution(client, "test-namespace", timeout=60, pollInterval=1, quietPolls=4)

        # 2 churning polls + 4 identical polls
        assert subscriptionAPI.get.call_count == 6

    def test_timeout_mid_churn_is_not_fatal(self, caplog):
        calls = []

        def perpetualChurnHandler(*args, **kwargs):
            if "namespace" in kwargs:
                generation = len(calls)
                calls.append(1)
                subscription = makeSubscription(
                    "test-operator",
                    "test-namespace",
                    "test-operator",
                    state="Installing",
                    installPlanGeneration=generation,
                )
                return ResourceList([subscription])
            return ResourceList([])

        client, _, _ = buildDynClient(perpetualChurnHandler, makeGetHandler())

        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0, 700]):
            with caplog.at_level(logging.WARNING, logger="mas.devops.olm"):
                result = waitForSubscriptionResolution(client, "test-namespace", timeout=600, pollInterval=1, quietPolls=4)

        # A still-churning cluster proceeds with whatever is visible rather
        # than failing: "nothing more is coming" cannot be disproved
        assert result is not None
        assert "was still changing after 600s" in caplog.text

    def test_cluster_wide_scope_lists_all_namespaces(self):
        settled = makeSubscription("test-operator", "other-namespace", "test-operator", state="AtLatestKnown")
        client, subscriptionAPI, _ = buildDynClient(makeGetHandler(allResponse=[settled]), makeGetHandler())

        with patch("mas.devops.olm.sleep"):
            waitForSubscriptionResolution(client, namespace=None, timeout=60, pollInterval=1, quietPolls=2)

        # The kwargs-free listing is the cluster-wide query
        assert all("namespace" not in call.kwargs for call in subscriptionAPI.get.call_args_list)

    def test_ignores_fields_that_churn_for_unrelated_reasons(self):
        """catalogHealth-style noise is not part of the resolution fingerprint.

        Simulated by returning the same resolution fingerprint on every poll
        from a fresh (thus attribute-different) Subscription object: only the
        fingerprinted fields may influence stability.
        """
        snapshots = [
            makeSubscription(
                "test-operator",
                "test-namespace",
                "test-operator",
                state="AtLatestKnown",
                installPlanRef="install-plan-1",
                installPlanGeneration=3,
                installedCSV="csv-1",
                currentCSV="csv-1",
            )
            for _ in range(2)
        ]
        client, subscriptionAPI, _ = buildDynClient(
            # Each poll returns a fresh Subscription object with the same
            # fingerprinted field values (one listing per sequence pop)
            makeGetHandler(namespaceResponse=ResponseSequence([[snapshots[0]], [snapshots[1]]])),
            makeGetHandler(),
        )

        with patch("mas.devops.olm.sleep"):
            waitForSubscriptionResolution(client, "test-namespace", timeout=60, pollInterval=1, quietPolls=2)

        assert subscriptionAPI.get.call_count == 2


class TestApplySubscriptionValidation:
    """Tests for applySubscription parameter validation (no cluster interaction)."""

    def test_invalid_on_approval_required_raises(self):
        with pytest.raises(OLMException, match="onApprovalRequired must be"):
            applySubscription(
                Mock(),
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                onApprovalRequired="bogus",
            )

    def test_mixed_namespace_tolerated_by_new_style_callers(self, caplog):
        # A dependency subscription in the namespace uses the default Automatic
        # mode: applying a Manual subscription must proceed with a warning, not
        # fail -- OLM auto-creates such subscriptions in real Manual namespaces
        # (for example ibm-truststore-mgr alongside ibm-sls)
        other = makeSubscription("other-operator", "test-namespace", "other-operator", approval=None)
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        client, _, installPlanAPI = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[other]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
        )

        with applySubscriptionIsolation():
            with caplog.at_level(logging.WARNING, logger="mas.devops.olm"):
                result = applySubscription(
                    client,
                    "test-namespace",
                    "test-operator",
                    packageChannel="stable",
                    catalogSource="test-catalog",
                    installPlanApproval="Manual",
                    onApprovalRequired="return",
                )

        assert isinstance(result, tuple)
        assert result[1]["installPlan"] == "install-plan-1"
        installPlanAPI.patch.assert_not_called()
        assert "mix of approval modes" in caplog.text
        assert "other-operator" in caplog.text


class TestApplySubscriptionApprovalHandling:
    """Tests for the opt-in approval handling modes of applySubscription."""

    def test_point_a_release_returns_subscription_and_approval_info(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        client, _, installPlanAPI = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
        )

        with applySubscriptionIsolation():
            result = applySubscription(
                client,
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                onApprovalRequired="return",
            )

        assert isinstance(result, tuple)
        subscriptionResult, approvalInfo = result
        assert subscriptionResult is subscription
        assert approvalInfo["installPlan"] == "install-plan-1"
        assert approvalInfo["subscription"] == "test-operator"
        assert approvalInfo["package"] == "test-operator"
        assert approvalInfo["csvNames"] == ["test-operator.v1.0.0"]
        assert approvalInfo["currentCSV"] == "test-operator.v1.0.0"
        assert approvalInfo["targetCSV"] == "test-operator.v1.0.0"
        installPlanAPI.patch.assert_not_called()

    def test_manual_with_starting_csv_releases_without_patching(self):
        # Manual + startingCSV with release handling: the pending initial
        # InstallPlan is released to the caller without ever being approved
        # by applySubscription itself
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        client, _, installPlanAPI = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
        )

        with applySubscriptionIsolation():
            result = applySubscription(
                client,
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                startingCSV="test-operator.v1.0.0",
                onApprovalRequired="return",
            )

        assert isinstance(result, tuple)
        assert result[1]["installPlan"] == "install-plan-1"
        installPlanAPI.patch.assert_not_called()

    def test_own_subscription_excluded_from_consistency_check(self, caplog):
        # The namespace listing contains only the subscription being applied
        # (in a different mode): it must be excluded from the consistency check
        own = makeSubscription("test-operator", "test-namespace", "test-operator", approval=None)
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[own]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
        )

        with applySubscriptionIsolation():
            with caplog.at_level(logging.WARNING, logger="mas.devops.olm"):
                result = applySubscription(
                    client,
                    "test-namespace",
                    "test-operator",
                    packageChannel="stable",
                    catalogSource="test-catalog",
                    installPlanApproval="Manual",
                    onApprovalRequired="return",
                )

        assert isinstance(result, tuple)
        # The only other subscription in the namespace is the one being applied,
        # so no mixed-mode warning may be logged
        assert "mix of approval modes" not in caplog.text

    def test_callback_release_invokes_callback_with_approval_info(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        callback = Mock(return_value=False)
        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=pendingPlan),
        )

        with applySubscriptionIsolation():
            result = applySubscription(
                client,
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                onApprovalRequired=callback,
            )

        assert isinstance(result, tuple)
        callback.assert_called_once()
        approvalInfo = callback.call_args[0][0]
        assert approvalInfo["installPlan"] == "install-plan-1"
        assert approvalInfo["package"] == "test-operator"

    def test_callback_continue_waits_until_approved_out_of_band(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="AtLatestKnown", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        completePlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Complete",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        callback = Mock(return_value=True)
        client, _, _ = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=ResponseSequence([pendingPlan, completePlan])),
        )

        with applySubscriptionIsolation():
            result = applySubscription(
                client,
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                onApprovalRequired=callback,
            )

        assert not isinstance(result, tuple)
        assert result is subscription
        callback.assert_called_once()

    def test_point_b_release_returns_pending_upgrade_plan(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v0.9.0"
        )
        completePlan = makeInstallPlan(
            "install-plan-initial",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Complete",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        pendingUpgradePlan = makeInstallPlan(
            "install-plan-upgrade",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        client, _, installPlanAPI = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[]),
            makeGetHandler(labelResponse=[completePlan, pendingUpgradePlan], nameResponse=completePlan),
        )

        with applySubscriptionIsolation():
            result = applySubscription(
                client,
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                startingCSV="test-operator.v1.0.0",
                onApprovalRequired="return",
            )

        assert isinstance(result, tuple)
        subscriptionResult, approvalInfo = result
        assert subscriptionResult is subscription
        assert approvalInfo["installPlan"] == "install-plan-upgrade"
        assert approvalInfo["currentCSV"] == "test-operator.v0.9.0"
        assert approvalInfo["targetCSV"] == "test-operator.v2.0.0"
        installPlanAPI.patch.assert_not_called()

    def test_manual_with_starting_csv_waits_for_out_of_band_approval(self):
        # Manual + startingCSV on the default "wait" handling: the initial
        # InstallPlan to startingCSV is never approved by applySubscription
        # itself -- the function waits for the approval to be given out-of-band
        # (here the plan transitions to Complete without any patch) and then
        # returns the subscription once installedCSV reaches startingCSV
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pendingPlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "RequiresApproval",
            approved=False,
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        completePlan = makeInstallPlan(
            "install-plan-1",
            "test-namespace",
            ["test-operator.v1.0.0"],
            "Complete",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        # The plan is polled once while awaiting approval, then again once
        # the out-of-band approval has been given
        client, _, installPlanAPI = buildDynClient(
            makeGetHandler(labelResponse=[subscription], nameResponse=subscription, namespaceResponse=[]),
            makeGetHandler(labelResponse=[pendingPlan], nameResponse=ResponseSequence([pendingPlan, completePlan])),
        )

        with applySubscriptionIsolation():
            result = applySubscription(
                client,
                "test-namespace",
                "test-operator",
                packageChannel="stable",
                catalogSource="test-catalog",
                installPlanApproval="Manual",
                startingCSV="test-operator.v1.0.0",
            )

        assert not isinstance(result, tuple)
        assert result is subscription
        assert pendingPlan.spec.approved is False
        installPlanAPI.patch.assert_not_called()


class TestGetNamespaceApprovalStatus:
    """Tests for getNamespaceApprovalStatus."""

    def test_empty_namespace(self):
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[]), makeGetHandler(namespaceResponse=[]))

        assert getNamespaceApprovalStatus(client, "test-namespace") == {
            "namespace": "test-namespace",
            "approvalMode": None,
            "pendingApprovals": [],
            "blocking": False,
        }

    def test_manual_subscription_without_pending_plan(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="AtLatestKnown", installedCSV="test-operator.v1.0.0"
        )
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[subscription]), makeGetHandler(namespaceResponse=[]))

        status = getNamespaceApprovalStatus(client, "test-namespace")

        assert status == {
            "namespace": "test-namespace",
            "approvalMode": "Manual",
            "pendingApprovals": [],
            "blocking": False,
        }

    def test_pending_approvals_enriched_and_blocking(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v1.0.0", "test-operator.v2.0.0"],
            "RequiresApproval",
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        complete = makeInstallPlan("install-plan-complete", "test-namespace", ["test-operator.v0.9.0"], "Complete")
        installing = makeInstallPlan("install-plan-installing", "test-namespace", ["test-operator.v3.0.0"], "Installing")

        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending, complete, installing]),
        )

        status = getNamespaceApprovalStatus(client, "test-namespace")

        assert status == {
            "namespace": "test-namespace",
            "approvalMode": "Manual",
            "pendingApprovals": [
                {
                    "installPlan": "install-plan-pending",
                    "namespace": "test-namespace",
                    "subscription": "test-operator",
                    "package": "test-operator",
                    "csvNames": ["test-operator.v1.0.0", "test-operator.v2.0.0"],
                    "currentCSV": "test-operator.v1.0.0",
                    "targetCSV": "test-operator.v2.0.0",
                    "created": "2026-11-15T10:00:00Z",
                }
            ],
            "blocking": True,
        }

    def test_pending_approval_resolved_via_label_fallback(self):
        subscription = makeSubscription("test-operator-sub", "test-namespace", "test-operator", approval="Manual", installedCSV="test-operator.v1.0.0")
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            labels={"operators.coreos.com/test-operator.test-namespace": ""},
        )

        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending]),
        )

        status = getNamespaceApprovalStatus(client, "test-namespace")

        assert status["pendingApprovals"][0]["subscription"] == "test-operator-sub"
        assert status["pendingApprovals"][0]["package"] == "test-operator"
        assert status["blocking"] is True

    def test_mixed_modes_reported_not_raised(self):
        # OLM auto-creates dependency subscriptions that can legitimately mix
        # modes in one namespace: the status function reports the mix instead
        # of raising (getSubscriptionApprovalMode remains the strict accessor)
        manual = makeSubscription("manual-operator", "test-namespace", "manual-operator", approval="Manual")
        automatic = makeSubscription("automatic-operator", "test-namespace", "automatic-operator", approval=None)
        client, _, _ = buildDynClient(makeGetHandler(namespaceResponse=[manual, automatic]), makeGetHandler(namespaceResponse=[]))

        status = getNamespaceApprovalStatus(client, "test-namespace")

        assert status["approvalMode"] == "Mixed"
        assert status["blocking"] is False

    def test_pending_approvals_share_the_apply_subscription_release_contract(self):
        # The pendingApprovals entries must be the same shape as the approval
        # info dicts applySubscription returns in its release path (Phase 1's
        # test_point_a_release_returns_subscription_and_approval_info pins the
        # same keys on that side)
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", approval="Manual", installedCSV="test-operator.v1.0.0")
        pending = makeInstallPlan(
            "install-plan-pending",
            "test-namespace",
            ["test-operator.v2.0.0"],
            "RequiresApproval",
            ownerRefs=[makeOwnerRef("Subscription", "test-operator")],
        )
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending]),
        )

        status = getNamespaceApprovalStatus(client, "test-namespace")

        assert set(status["pendingApprovals"][0]) == {
            "installPlan",
            "namespace",
            "subscription",
            "package",
            "csvNames",
            "currentCSV",
            "targetCSV",
            "created",
        }


class TestIsApprovalRequired:
    """Tests for isApprovalRequired."""

    def test_true_when_any_plan_requires_approval(self):
        pending = makeInstallPlan("install-plan-pending", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval")
        complete = makeInstallPlan("install-plan-complete", "test-namespace", ["test-operator.v1.0.0"], "Complete")
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(namespaceResponse=[complete, pending]))

        assert isApprovalRequired(client, "test-namespace") is True

    def test_false_when_nothing_requires_approval(self):
        complete = makeInstallPlan("install-plan-complete", "test-namespace", ["test-operator.v1.0.0"], "Complete")
        installing = makeInstallPlan("install-plan-installing", "test-namespace", ["test-operator.v2.0.0"], "Installing")
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(namespaceResponse=[complete, installing]))

        assert isApprovalRequired(client, "test-namespace") is False

    def test_false_when_no_install_plans(self):
        client, _, _ = buildDynClient(makeGetHandler(), makeGetHandler(namespaceResponse=[]))

        assert isApprovalRequired(client, "test-namespace") is False


class TestWaitForNamespaceApprovals:
    """Tests for waitForNamespaceApprovals."""

    def test_returns_immediately_when_nothing_pending(self):
        subscription = makeSubscription("test-operator", "test-namespace", "test-operator", approval="Manual", state="AtLatestKnown")
        onPending = Mock()
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[]),
        )

        with patch("mas.devops.olm.sleep"):
            status = waitForNamespaceApprovals(client, "test-namespace", timeout=60, onPending=onPending)

        assert status["blocking"] is False
        onPending.assert_not_called()

    def test_returns_when_approval_resolved_out_of_band(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pending = makeInstallPlan(
            "install-plan-pending", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=ResponseSequence([[pending], []])),
        )

        with patch("mas.devops.olm.sleep"):
            status = waitForNamespaceApprovals(client, "test-namespace", timeout=60)

        assert status["blocking"] is False
        assert status["pendingApprovals"] == []

    def test_on_pending_invoked_every_poll_with_status_and_counter(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pending = makeInstallPlan(
            "install-plan-pending", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        onPending = Mock(return_value=None)
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=ResponseSequence([[pending], [pending], []])),
        )

        with patch("mas.devops.olm.sleep"):
            status = waitForNamespaceApprovals(client, "test-namespace", timeout=60, onPending=onPending)

        assert status["blocking"] is False
        assert onPending.call_count == 2
        firstStatus, firstCount = onPending.call_args_list[0][0]
        secondStatus, secondCount = onPending.call_args_list[1][0]
        assert firstCount == 1
        assert secondCount == 2
        assert firstStatus["blocking"] is True
        assert firstStatus["pendingApprovals"][0]["installPlan"] == "install-plan-pending"

    def test_on_pending_returning_false_aborts_with_blocking_status(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pending = makeInstallPlan(
            "install-plan-pending", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        onPending = Mock(return_value=False)
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending]),
        )

        with patch("mas.devops.olm.sleep"):
            status = waitForNamespaceApprovals(client, "test-namespace", timeout=60, onPending=onPending)

        assert status["blocking"] is True
        assert status["pendingApprovals"][0]["installPlan"] == "install-plan-pending"
        onPending.assert_called_once()

    def test_raises_olm_timeout_error_on_expiry(self):
        subscription = makeSubscription(
            "test-operator", "test-namespace", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0"
        )
        pending = makeInstallPlan(
            "install-plan-pending", "test-namespace", ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        client, _, _ = buildDynClient(
            makeGetHandler(namespaceResponse=[subscription]),
            makeGetHandler(namespaceResponse=[pending]),
        )

        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0, 500]):
            with pytest.raises(OLMTimeoutError):
                waitForNamespaceApprovals(client, "test-namespace", timeout=300)


class TestResolveApprovalMode:
    """Tests for resolveApprovalMode (explicit > OLM_APPROVAL_MODE env > None)."""

    def test_explicit_value_takes_precedence_over_env(self):
        assert resolveApprovalMode("Automatic", getenv=lambda name: "Manual") == "Automatic"

    def test_env_used_when_explicit_unset(self):
        assert resolveApprovalMode(getenv=lambda name: "Manual" if name == "OLM_APPROVAL_MODE" else None) == "Manual"

    def test_none_when_neither_set(self):
        assert resolveApprovalMode(getenv=lambda name: None) is None

    def test_invalid_env_value_raises_naming_the_variable(self):
        with pytest.raises(ValueError, match="OLM_APPROVAL_MODE must be one of: Automatic, Manual \\(found 'banana'\\)"):
            resolveApprovalMode(getenv=lambda name: "banana")


class TestResolveApprovalTimeout:
    """Tests for resolveApprovalTimeout (explicit > OLM_APPROVAL_TIMEOUT env > None)."""

    def test_explicit_value_takes_precedence_over_env(self):
        assert resolveApprovalTimeout(300, getenv=lambda name: "600") == 300

    def test_env_used_when_explicit_unset(self):
        assert resolveApprovalTimeout(getenv=lambda name: "600" if name == "OLM_APPROVAL_TIMEOUT" else None) == 600

    def test_none_when_neither_set(self):
        assert resolveApprovalTimeout(getenv=lambda name: None) is None

    def test_non_integer_env_value_raises_naming_the_variable(self):
        with pytest.raises(ValueError, match="OLM_APPROVAL_TIMEOUT must be an integer number of seconds \\(found 'soon'\\)"):
            resolveApprovalTimeout(getenv=lambda name: "soon")


class TestApprovalNotices:
    """Tests for the approval info formatting helpers."""

    APPROVAL = {
        "installPlan": "install-plan-1",
        "namespace": "test-namespace",
        "subscription": "test-operator",
        "package": "test-operator",
        "csvNames": ["test-operator.v2.0.0"],
        "currentCSV": "test-operator.v1.0.0",
        "targetCSV": "test-operator.v2.0.0",
        "created": "2026-11-27T12:00:00Z",
    }

    def test_command_is_a_merge_patch(self):
        assert (
            formatInstallPlanApprovalCommand(self.APPROVAL)
            == 'oc patch installplan/install-plan-1 -n test-namespace --type merge -p \'{"spec":{"approved":true}}\''
        )

    def test_commands_join_indented_one_per_line(self):
        commands = formatApproveCommands([self.APPROVAL, dict(self.APPROVAL, installPlan="install-plan-2")])
        assert commands == "\n".join(
            [
                '  oc patch installplan/install-plan-1 -n test-namespace --type merge -p \'{"spec":{"approved":true}}\'',
                '  oc patch installplan/install-plan-2 -n test-namespace --type merge -p \'{"spec":{"approved":true}}\'',
            ]
        )

    def test_empty_pending_formats_to_no_commands(self):
        assert formatApproveCommands([]) == ""

    def test_notice_contains_plan_package_and_csv_transition(self):
        lines = formatInstallPlanApprovalNotice(self.APPROVAL)
        assert lines[0] == "Waiting for manual approval of install plan install-plan-1 in namespace test-namespace"
        assert "test-operator.v1.0.0 -> test-operator.v2.0.0" in lines[1]
        assert "test-operator.v2.0.0" in lines[2]

    def test_notice_handles_no_current_csv(self):
        lines = formatInstallPlanApprovalNotice(dict(self.APPROVAL, currentCSV=None))
        assert "(not installed) -> test-operator.v2.0.0" in lines[1]

    def test_utc_timestamp_format(self):
        assert formatUtcTimestamp(1764240000) == "2025-11-27 10:40:00 UTC"


class TestFormatUnconvergedSubscriptions:
    """Tests for the per-Subscription lines of a convergence timeout message."""

    @staticmethod
    def _entry(**overrides):
        entry = {
            "name": "test-operator",
            "installedCSV": "test-operator.v1.0.0",
            "targetCSV": "test-operator.v2.0.0",
            "state": "UpgradePending",
            "converged": False,
            "skipped": False,
            "skipReason": None,
            "resolutionError": None,
        }
        entry.update(overrides)
        return entry

    def test_one_unconverged_subscription_per_line(self):
        lines = formatUnconvergedSubscriptions({"subscriptions": [self._entry()]}).split("\n")
        assert lines == ["  test-operator: test-operator.v1.0.0 -> test-operator.v2.0.0 (state: UpgradePending)"]

    def test_not_installed_and_resolution_error_are_reported(self):
        lines = formatUnconvergedSubscriptions({"subscriptions": [self._entry(installedCSV=None, resolutionError="constraints not satisfiable")]}).split("\n")
        assert lines[0] == "  test-operator: (not installed) -> test-operator.v2.0.0 (state: UpgradePending)"
        assert lines[1] == "    resolution error: constraints not satisfiable"

    def test_converged_subscriptions_are_omitted_and_skipped_are_named(self):
        status = {
            "subscriptions": [self._entry(converged=True), self._entry(name="other-operator", converged=None, skipped=True, skipReason="no PackageManifest")]
        }
        assert formatUnconvergedSubscriptions(status) == "  other-operator: skipped (no PackageManifest)"

    def test_no_subscriptions_formats_to_empty_string(self):
        assert formatUnconvergedSubscriptions({"subscriptions": []}) == ""


class TestWaitForClusterConvergence:
    """Tests for the cluster-wide convergence wait in waitForClusterConvergence."""

    def _manifestHandler(self, channels={"stable": "test-operator.v2.0.0"}):
        return makeNamespaceMapHandler(nameResponse=makePackageManifest("test-operator", channels=channels))

    def _client(self, subscriptionsByNamespace, installPlansByNamespace, installPlansClusterWide):
        client, _, _ = buildDynClient(
            makeNamespaceMapHandler(namespaceMap=subscriptionsByNamespace, allResponse=[]),
            makeNamespaceMapHandler(namespaceMap=installPlansByNamespace, allResponse=installPlansClusterWide),
            self._manifestHandler(),
        )
        return client

    def _pendingPlan(self, namespace="ns-a", name="install-plan-1"):
        return makeInstallPlan(name, namespace, ["test-operator.v2.0.0"], "RequiresApproval", ownerRefs=[makeOwnerRef("Subscription", "test-operator")])

    def _convergedSubscription(self, namespace="ns-a", name="test-operator"):
        return makeSubscription(name, namespace, "test-operator", state="AtLatestKnown", installedCSV="test-operator.v2.0.0", channel="stable")

    def _unconvergedSubscription(self, namespace="ns-a", name="test-operator", **kwargs):
        return makeSubscription(name, namespace, "test-operator", state="UpgradePending", installedCSV="test-operator.v1.0.0", channel="stable", **kwargs)

    def test_no_pending_plans_is_a_noop(self):
        client = self._client({}, {}, [])

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual")

        assert result == {"waited": False, "namespaces": [], "statuses": {}}

    def test_non_manual_context_fails_fast_with_commands_and_remedy(self):
        client = self._client({"ns-a": [self._unconvergedSubscription()]}, {"ns-a": [self._pendingPlan()]}, [self._pendingPlan()])

        with patch("mas.devops.olm.sleep"):
            with pytest.raises(OLMException) as excinfo:
                waitForClusterConvergence(client, approvalMode=None)

        message = str(excinfo.value)
        # An unset mode is an Automatic context: fail fast with the approve
        # command and the remedy
        assert "waiting for manual approval in namespace ns-a" in message
        assert "approval mode is 'Automatic'" in message
        assert "oc patch installplan/install-plan-1" in message
        assert "OLM_APPROVAL_MODE=Manual" in message

    def test_manual_context_waits_until_converged(self):
        client = self._client(
            {"ns-a": ResponseSequence([[self._unconvergedSubscription()], [self._convergedSubscription()]])},
            {"ns-a": [self._pendingPlan()]},
            [self._pendingPlan()],
        )

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual")

        assert result["waited"] is True
        assert result["namespaces"] == ["ns-a"]
        assert result["statuses"]["ns-a"]["converged"] is True

    def test_on_pending_false_aborts_at_first_poll(self):
        # The same abort contract as the namespace waits: a callback returning
        # False stops the wait, here before any convergence snapshot is taken
        client = self._client({"ns-a": [self._unconvergedSubscription()]}, {"ns-a": [self._pendingPlan()]}, [self._pendingPlan()])

        def onPending(clusterStatus, pollCount):
            assert pollCount == 1
            assert clusterStatus["outstanding"] == ["ns-a"]
            return False

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual", onPending=onPending)

        assert result["waited"] is True
        assert result["namespaces"] == ["ns-a"]
        assert result["statuses"] == {}

    def test_on_pending_false_aborts_mid_wait(self):
        # The subscription stays unconverged through the loop's first snapshot
        # (the first two responses are consumed by discovery -- initial and
        # the loop's re-discovery) and would converge on the next, but the
        # callback aborts on poll 2: the partial (unconverged) status is
        # returned and the converged state is never fetched
        client = self._client(
            {
                "ns-a": ResponseSequence(
                    [
                        [self._unconvergedSubscription()],
                        [self._unconvergedSubscription()],
                        [self._unconvergedSubscription()],
                        [self._convergedSubscription()],
                    ]
                )
            },
            {"ns-a": [self._pendingPlan()]},
            [self._pendingPlan()],
        )

        polls = []

        def onPending(clusterStatus, pollCount):
            polls.append(pollCount)
            return pollCount != 2

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual", onPending=onPending)

        assert polls == [1, 2]
        assert result["waited"] is True
        assert result["namespaces"] == ["ns-a"]
        # The poll-2 snapshot (still unconverged) is what the caller gets
        assert result["statuses"]["ns-a"]["converged"] is False

    def test_late_entrant_namespace_joins_the_scope(self):
        # Discovery: poll 1 sees only ns-a's plan, poll 2 onward sees ns-b's
        # too (the second step of a multi-step upgrade path)
        planA = self._pendingPlan("ns-a", "install-plan-a")
        planB = self._pendingPlan("ns-b", "install-plan-b")
        client = self._client(
            {
                "ns-a": ResponseSequence(
                    [[self._unconvergedSubscription("ns-a")], [self._convergedSubscription("ns-a")], [self._convergedSubscription("ns-a")]]
                ),
                "ns-b": ResponseSequence([[self._unconvergedSubscription("ns-b")], [self._convergedSubscription("ns-b")]]),
            },
            {"ns-a": [planA], "ns-b": [planB]},
            ResponseSequence([[planA], [planA, planB]]),
        )

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual")

        assert result["namespaces"] == ["ns-a", "ns-b"]
        assert result["statuses"]["ns-a"]["converged"] is True
        assert result["statuses"]["ns-b"]["converged"] is True

    def test_namespace_leaves_scope_only_on_convergence(self):
        # The plan leaves RequiresApproval (approved) after discovery but the
        # subscription is still rolling out: the namespace must stay in scope
        # until it converges, not until discovery stops listing it
        plan = self._pendingPlan()
        client = self._client(
            {"ns-a": ResponseSequence([[self._unconvergedSubscription()], [self._convergedSubscription()]])},
            {"ns-a": [plan]},
            ResponseSequence([[plan], []]),
        )

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual")

        assert result["waited"] is True
        assert result["namespaces"] == ["ns-a"]
        assert result["statuses"]["ns-a"]["converged"] is True

    def test_transient_resolution_error_after_approval_keeps_waiting(self):
        """The ResolutionFailed transient outlives the approval itself (cluster-wide).

        The moment a plan is approved it leaves RequiresApproval, but OLM
        keeps the ResolutionFailed condition until the plan has finished
        applying. The wait keys on convergence rather than on classifying
        the condition, so the cluster-wide gate survives this window too.
        """
        conditions = [makeCondition("ResolutionFailed", "True", "constraints not satisfiable")]
        transient = makeSubscription(
            "test-operator",
            "ns-a",
            "test-operator",
            state="UpgradePending",
            installedCSV="test-operator.v1.0.0",
            installPlanRef="install-plan-1",
            channel="stable",
            conditions=conditions,
        )
        applyingPlan = makeInstallPlan(
            "install-plan-1", "ns-a", ["test-operator.v2.0.0"], "Completed", ownerRefs=[makeOwnerRef("Subscription", "test-operator")]
        )
        pendingPlan = self._pendingPlan()
        client = self._client(
            {"ns-a": ResponseSequence([[transient], [self._convergedSubscription()]])},
            {"ns-a": [applyingPlan]},
            ResponseSequence([[pendingPlan], []]),
        )

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual")

        assert result["statuses"]["ns-a"]["converged"] is True

    def test_resolution_error_keeps_waiting_and_is_reported_at_deadline(self):
        """A ResolutionFailed condition is diagnostic, not a fail-fast trigger (cluster-wide).

        The wait keeps polling through the condition, and the deadline
        expiry report carries it: the "why" is delivered once, at the
        deadline, instead of being classified mid-wait.
        """
        conditions = [makeCondition("ResolutionFailed", "True", "no matching package in catalog")]
        broken = makeSubscription("broken-operator", "ns-a", "test-operator", channel="stable", conditions=conditions)
        healthy = self._unconvergedSubscription()
        client = self._client(
            {"ns-a": [healthy, broken]},
            {"ns-a": [self._pendingPlan()]},
            [self._pendingPlan()],
        )

        # timeout=0: the namespace's deadline expires on the first loop
        # iteration (see test_deadline_expiry_lists_subscriptions_and_commands)
        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0] * 20):
            with pytest.raises(OLMTimeoutError) as excinfo:
                waitForClusterConvergence(client, timeout=0, approvalMode="Manual")

        message = str(excinfo.value)
        assert "broken-operator: (not installed) -> test-operator.v2.0.0" in message
        assert "resolution error: no matching package in catalog" in message

    def test_failed_install_plan_fails_fast_naming_the_plan(self):
        watcher = makeSubscription(
            "watching-operator",
            "ns-a",
            "test-operator",
            state="UpgradePending",
            installedCSV="test-operator.v1.0.0",
            installPlanRef="install-plan-failed",
            channel="stable",
        )
        healthy = self._unconvergedSubscription()
        failedPlan = makeInstallPlan("install-plan-failed", "ns-a", ["test-operator.v2.0.0"], "Failed")
        client = self._client(
            {"ns-a": [healthy, watcher]},
            {"ns-a": [self._pendingPlan(), failedPlan]},
            [self._pendingPlan()],
        )

        with patch("mas.devops.olm.sleep"):
            with pytest.raises(OLMException, match="install-plan-failed"):
                waitForClusterConvergence(client, approvalMode="Manual")

    def test_mixed_namespace_is_not_fatal(self):
        automaticSubscriber = makeSubscription(
            "auto-operator", "ns-a", "test-operator", approval="Automatic", state="AtLatestKnown", installedCSV="test-operator.v2.0.0", channel="stable"
        )
        manualUnconverged = makeSubscription(
            "test-operator", "ns-a", "test-operator", approval="Manual", state="UpgradePending", installedCSV="test-operator.v1.0.0", channel="stable"
        )
        manualConverged = makeSubscription(
            "test-operator", "ns-a", "test-operator", approval="Manual", state="AtLatestKnown", installedCSV="test-operator.v2.0.0", channel="stable"
        )
        client = self._client(
            {"ns-a": ResponseSequence([[manualUnconverged, automaticSubscriber], [manualConverged, automaticSubscriber]])},
            {"ns-a": [self._pendingPlan()]},
            [self._pendingPlan()],
        )

        with patch("mas.devops.olm.sleep"):
            result = waitForClusterConvergence(client, approvalMode="Manual")

        assert result["statuses"]["ns-a"]["approvalMode"] == "Mixed"
        assert result["statuses"]["ns-a"]["converged"] is True

    def test_deadline_expiry_lists_subscriptions_and_commands(self):
        client = self._client(
            {"ns-a": [self._unconvergedSubscription()]},
            {"ns-a": [self._pendingPlan()]},
            [self._pendingPlan()],
        )

        # timeout=0: the namespace's deadline expires on the first loop
        # iteration. time() must return an increasing value past the deadline
        # (firstSeen = entry time + 0)
        with patch("mas.devops.olm.sleep"), patch("mas.devops.olm.time", side_effect=[0] * 20):
            with pytest.raises(OLMTimeoutError) as excinfo:
                waitForClusterConvergence(client, timeout=0, approvalMode="Manual")

        message = str(excinfo.value)
        assert "Timed out waiting for install plan approval in namespace ns-a" in message
        assert "test-operator: test-operator.v1.0.0 -> test-operator.v2.0.0" in message
        assert "To grant approval run:" in message
        assert "oc patch installplan/install-plan-1" in message

    def test_on_pending_receives_cluster_status_and_poll_numbers(self):
        # The subscription sequence accounts for the discovery calls: initial
        # discovery and the loop's re-discovery consume the first two
        # snapshots, the loop's convergence snapshot the third (still
        # unconverged -- poll 2 fires), the next iteration converges
        client = self._client(
            {
                "ns-a": ResponseSequence(
                    [[self._unconvergedSubscription()], [self._unconvergedSubscription()], [self._unconvergedSubscription()], [self._convergedSubscription()]]
                )
            },
            {"ns-a": [self._pendingPlan()]},
            [self._pendingPlan()],
        )
        calls = []

        def onPending(clusterStatus, pollCount):
            calls.append((clusterStatus, pollCount))

        with patch("mas.devops.olm.sleep"):
            waitForClusterConvergence(client, approvalMode="Manual", onPending=onPending)

        # Poll 1 fires right after discovery (before any snapshot, statuses
        # empty) so the caller can report the full scope up front; the loop
        # fires poll 2 with the first snapshot
        assert [pollCount for _, pollCount in calls] == [1, 2]
        firstStatus, _ = calls[0]
        assert firstStatus["outstanding"] == ["ns-a"]
        assert firstStatus["deadlines"] == {"ns-a": None}
        assert firstStatus["statuses"] == {}
        assert firstStatus["pendingApprovals"][0]["installPlan"] == "install-plan-1"
        secondStatus, _ = calls[1]
        assert secondStatus["outstanding"] == ["ns-a"]
        assert secondStatus["statuses"]["ns-a"]["converged"] is False


# Made with Bob
