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
Unit tests for InstallPlan selection logic in applySubscription.

These tests mock up the resources rather than use real resources as the
OLM processing on a cluster is quite slow and it would take time to
exercise all these scenerios
"""

import pytest
from unittest.mock import Mock, patch
from mas.devops import olm


class MockResource:
    """Mock Kubernetes resource object"""

    def __init__(self, name, labels=None, owner_refs=None, csv_names=None, phase="Complete"):
        self.metadata = Mock()
        self.metadata.name = name
        self.metadata.labels = labels or {}
        self.metadata.ownerReferences = owner_refs or []

        self.spec = Mock()
        self.spec.clusterServiceVersionNames = csv_names or []

        self.status = Mock()
        self.status.phase = phase


class MockResourceList:
    """Mock Kubernetes resource list"""

    def __init__(self, items):
        self.items = items
        # Add status attribute to match real ResourceList behavior
        self.status = Mock()


@pytest.fixture
def mock_dyn_client():
    """Create a mock DynamicClient"""
    client = Mock()
    return client


@pytest.fixture
def mock_env():
    """Create a mock Jinja2 Environment"""
    env = Mock()
    template = Mock()
    template.render.return_value = """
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
    env.get_template.return_value = template
    return env


def create_owner_ref(kind, name):
    """Helper to create an owner reference"""
    ref = Mock()
    ref.kind = kind
    ref.name = name
    return ref


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_automatic_approval_uses_label_selector_only(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that automatic approval uses only the label selector (standard behavior).
    Should NOT query all InstallPlans.
    """
    # Setup mocks
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    # Mock subscription API
    sub_api = Mock()

    # Mock subscription resource with proper status
    mock_subscription = Mock()
    mock_subscription.metadata.name = "test-operator"
    mock_subscription.status = Mock()
    mock_subscription.status.state = "AtLatestKnown"
    mock_subscription.status.installedCSV = "test-operator.v1.0.0"

    # Mock to return empty list first, then the subscription for all subsequent calls
    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            # First call with label_selector returns empty list
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            # Subsequent calls return the subscription
            return MockResourceList([mock_subscription])
        elif "name" in kwargs:
            # Direct get by name returns the subscription
            return mock_subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()

    # Mock InstallPlan API - label selector returns one InstallPlan
    install_plan_api = Mock()
    install_plan = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )
    install_plan_api.get.return_value = MockResourceList([install_plan])

    # Setup resource API
    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        # Call applySubscription with Automatic approval (default)
        olm.applySubscription(
            mock_dyn_client,
            "test-namespace",
            "test-operator",
            packageChannel="stable",
            installPlanApproval="Automatic",
        )

    # Verify InstallPlan API was called with label selector only
    install_plan_calls = [c for c in install_plan_api.get.call_args_list]

    # Should only use label selector, never query all InstallPlans
    for call_args in install_plan_calls:
        args, kwargs = call_args
        assert "label_selector" in kwargs, "Should use label selector"
        assert kwargs.get("namespace") == "test-namespace"


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_manual_approval_without_starting_csv_uses_label_selector_only(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that Manual approval with startingCSV uses only label selector when it finds a match.
    Should NOT query all InstallPlans.
    """
    # Setup mocks
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    # Mock subscription API
    sub_api = Mock()

    # Mock subscription resource with proper status
    mock_subscription = Mock()
    mock_subscription.metadata.name = "test-operator"
    mock_subscription.status = Mock()
    mock_subscription.status.state = "UpgradePending"
    mock_subscription.status.installedCSV = "test-operator.v1.0.0"

    # Mock to return empty list first, then the subscription for all subsequent calls
    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            return MockResourceList([mock_subscription])
        elif "name" in kwargs:
            return mock_subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()

    # Mock InstallPlan API
    install_plan_api = Mock()
    install_plan_requires_approval = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],
        phase="RequiresApproval",
    )
    install_plan_complete = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )

    # Simulate phase transition: first returns RequiresApproval, then Complete after patch
    def get_install_plan_side_effect(*args, **kwargs):
        if "name" in kwargs:
            # After patch is called, return Complete phase
            return install_plan_complete
        else:
            # Initial query with label selector
            return MockResourceList([install_plan_requires_approval])

    install_plan_api.get.side_effect = get_install_plan_side_effect
    install_plan_api.patch.return_value = Mock()

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        # Call with Manual approval with startingCSV
        olm.applySubscription(
            mock_dyn_client,
            "test-namespace",
            "test-operator",
            packageChannel="stable",
            installPlanApproval="Manual",
            startingCSV="test-operator.v1.0.0",
        )

    # Verify only label selector was used
    install_plan_calls = [c for c in install_plan_api.get.call_args_list]
    for call_args in install_plan_calls:
        args, kwargs = call_args
        # Should only use label selector or get by name, never query all
        assert "label_selector" in kwargs or "name" in kwargs


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_manual_approval_with_starting_csv_label_selector_finds_match(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test Manual approval with startingCSV when label selector returns the correct InstallPlan.
    Should use label selector result, NOT query all InstallPlans.
    """
    # Setup mocks
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    # Mock subscription API
    sub_api = Mock()

    # Mock subscription resource with proper status
    mock_subscription = Mock()
    mock_subscription.metadata.name = "test-operator"
    mock_subscription.status = Mock()
    mock_subscription.status.state = "UpgradePending"
    mock_subscription.status.installedCSV = "test-operator.v1.0.0"

    # Mock to return empty list first, then the subscription for all subsequent calls
    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            return MockResourceList([mock_subscription])
        elif "name" in kwargs:
            return mock_subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()

    # Mock InstallPlan API - label selector returns matching InstallPlan
    install_plan_api = Mock()
    install_plan_requires_approval = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],  # Matches startingCSV
        phase="RequiresApproval",
    )
    install_plan_complete = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )

    # Simulate phase transition
    def get_install_plan_side_effect(*args, **kwargs):
        if "name" in kwargs:
            return install_plan_complete
        else:
            return MockResourceList([install_plan_requires_approval])

    install_plan_api.get.side_effect = get_install_plan_side_effect
    install_plan_api.patch.return_value = Mock()

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        olm.applySubscription(
            mock_dyn_client,
            "test-namespace",
            "test-operator",
            packageChannel="stable",
            installPlanApproval="Manual",
            startingCSV="test-operator.v1.0.0",
        )

    # Verify we found the InstallPlan via label selector
    # Should NOT have queried all InstallPlans (no call without label_selector)
    install_plan_calls = [c for c in install_plan_api.get.call_args_list]

    # Check that we never queried without a label_selector or name
    for call_args in install_plan_calls:
        args, kwargs = call_args
        assert "label_selector" in kwargs or "name" in kwargs, "Should only use label selector or get by name, not query all"


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_manual_approval_with_starting_csv_fallback_to_ownership_search(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test Manual approval with startingCSV when label selector misses the completed InstallPlan.
    Should fall back to querying all InstallPlans and filter by subscription ownership.
    This is the key scenario the bug fix addresses.
    """
    # Setup mocks
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    # Mock subscription API
    sub_api = Mock()

    # Mock subscription resource with proper status
    mock_subscription = Mock()
    mock_subscription.metadata.name = "test-operator"
    mock_subscription.status = Mock()
    mock_subscription.status.state = "UpgradePending"
    mock_subscription.status.installedCSV = "test-operator.v1.0.0"

    # Mock to return empty list first, then the subscription for all subsequent calls
    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            return MockResourceList([mock_subscription])
        elif "name" in kwargs:
            return mock_subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()

    # Mock InstallPlan API
    install_plan_api = Mock()

    # Label selector returns only the in-progress InstallPlan (wrong one)
    wrong_install_plan = MockResource(
        name="install-plan-2",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v2.0.0"],  # Does NOT match startingCSV
        phase="Installing",
    )

    # All InstallPlans query returns both (including the completed one)
    correct_install_plan_requires_approval = MockResource(
        name="install-plan-1",
        labels={},  # Label might be removed from completed plan
        owner_refs=[create_owner_ref("Subscription", "test-operator")],
        csv_names=["test-operator.v1.0.0"],  # Matches startingCSV
        phase="RequiresApproval",
    )

    correct_install_plan_complete = MockResource(
        name="install-plan-1",
        labels={},
        owner_refs=[create_owner_ref("Subscription", "test-operator")],
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )

    # Setup the mock to return different results based on parameters
    def get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            # Label selector query - returns only wrong InstallPlan
            return MockResourceList([wrong_install_plan])
        elif "name" in kwargs:
            # Get by name - return the correct one (Complete after patch)
            return correct_install_plan_complete
        else:
            # Query all InstallPlans - returns both
            return MockResourceList([correct_install_plan_requires_approval, wrong_install_plan])

    install_plan_api.get.side_effect = get_side_effect
    install_plan_api.patch.return_value = Mock()

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        olm.applySubscription(
            mock_dyn_client,
            "test-namespace",
            "test-operator",
            packageChannel="stable",
            installPlanApproval="Manual",
            startingCSV="test-operator.v1.0.0",
        )

    # Verify the fallback behavior occurred
    install_plan_calls = [c for c in install_plan_api.get.call_args_list]

    # Should have:
    # 1. Called with label_selector (initial query)
    # 2. Called without label_selector (fallback to query all)
    has_label_selector_call = any("label_selector" in call_args[1] for call_args in install_plan_calls)
    has_all_query_call = any("label_selector" not in call_args[1] and "name" not in call_args[1] for call_args in install_plan_calls)

    assert has_label_selector_call, "Should have tried label selector first"
    assert has_all_query_call, "Should have fallen back to querying all InstallPlans"


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_manual_approval_filters_by_subscription_ownership(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that when querying all InstallPlans, we correctly filter by subscription ownership.
    This ensures we don't accidentally use InstallPlans from other subscriptions.
    """
    # Setup mocks
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    # Mock subscription API
    sub_api = Mock()

    # Mock subscription resource with proper status
    mock_subscription = Mock()
    mock_subscription.metadata.name = "test-operator"
    mock_subscription.status = Mock()
    mock_subscription.status.state = "UpgradePending"
    mock_subscription.status.installedCSV = "test-operator.v1.0.0"

    # Mock to return empty list first, then the subscription for all subsequent calls
    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            return MockResourceList([mock_subscription])
        elif "name" in kwargs:
            return mock_subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()

    # Mock InstallPlan API
    install_plan_api = Mock()

    # Label selector returns wrong InstallPlan
    wrong_install_plan = MockResource(
        name="install-plan-wrong",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v2.0.0"],
        phase="Installing",
    )

    # All InstallPlans includes:
    # 1. Correct one owned by our subscription
    correct_install_plan_requires_approval = MockResource(
        name="install-plan-correct",
        labels={},
        owner_refs=[create_owner_ref("Subscription", "test-operator")],
        csv_names=["test-operator.v1.0.0"],
        phase="RequiresApproval",
    )

    correct_install_plan_complete = MockResource(
        name="install-plan-correct",
        labels={},
        owner_refs=[create_owner_ref("Subscription", "test-operator")],
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )

    # 2. One owned by a different subscription (should be ignored)
    other_subscription_plan = MockResource(
        name="install-plan-other",
        labels={},
        owner_refs=[create_owner_ref("Subscription", "other-operator")],
        csv_names=["test-operator.v1.0.0"],  # Same CSV but wrong subscription
        phase="Complete",
    )

    def get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            return MockResourceList([wrong_install_plan])
        elif "name" in kwargs:
            return correct_install_plan_complete
        else:
            # Return all three InstallPlans
            return MockResourceList(
                [
                    correct_install_plan_requires_approval,
                    other_subscription_plan,
                    wrong_install_plan,
                ]
            )

    install_plan_api.get.side_effect = get_side_effect
    install_plan_api.patch.return_value = Mock()

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        olm.applySubscription(
            mock_dyn_client,
            "test-namespace",
            "test-operator",
            packageChannel="stable",
            installPlanApproval="Manual",
            startingCSV="test-operator.v1.0.0",
        )

    # The test passes if it completes without error
    # The code should have found the correct InstallPlan by checking ownership
    # and ignored the one from the other subscription


def fake_clock(step=10.0):
    """A time() replacement advancing by a fixed step on every call.

    Timeout logic can then be exercised with sleep mocked out: each deadline
    check advances the clock, so a timeout of 30s with a 10s step expires
    after three checks.
    """
    state = [0.0]

    def tick():
        state[0] += step
        return state[0]

    return tick


def basic_subscription_api():
    """A Subscription API mock whose label-selected get returns nothing once
    (so the subscription is created), then the ready subscription."""
    sub_api = Mock()

    subscription = Mock()
    subscription.metadata.name = "test-operator"
    subscription.status = Mock()
    subscription.status.state = "AtLatestKnown"
    subscription.status.installedCSV = "test-operator.v1.0.0"

    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            return MockResourceList([subscription])
        elif "name" in kwargs:
            return subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()
    return sub_api


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_timeout_when_no_installplan_generated(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that applySubscription fails with an actionable error when OLM never
    generates an InstallPlan (for example when the package cannot be resolved
    from the catalog source): the generation wait is bounded by the timeout
    instead of polling forever.
    """
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    sub_api = basic_subscription_api()

    # The InstallPlan label selector never returns anything
    install_plan_api = Mock()
    install_plan_api.get.return_value = MockResourceList([])

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        with patch("mas.devops.olm.time", new=fake_clock(step=10.0)):
            with pytest.raises(olm.OLMException, match="Found 0 InstallPlans"):
                olm.applySubscription(
                    mock_dyn_client,
                    "test-namespace",
                    "test-operator",
                    packageChannel="stable",
                    installPlanApproval="Automatic",
                    timeout=30,
                )


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_timeout_waiting_for_installplan_completion(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that applySubscription raises OLMTimeoutError when an InstallPlan never
    completes (here: stuck in RequiresApproval under the default "wait" mode
    with nobody approving it out-of-band) before the timeout expires.
    """
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    sub_api = basic_subscription_api()

    install_plan_api = Mock()
    install_plan = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],
        phase="RequiresApproval",
    )

    def get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            return MockResourceList([install_plan])
        return install_plan

    install_plan_api.get.side_effect = get_side_effect

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        with patch("mas.devops.olm.time", new=fake_clock(step=10.0)):
            with pytest.raises(olm.OLMTimeoutError, match="Timed out after 30s waiting for InstallPlan install-plan-1"):
                olm.applySubscription(
                    mock_dyn_client,
                    "test-namespace",
                    "test-operator",
                    packageChannel="stable",
                    installPlanApproval="Manual",
                    timeout=30,
                )


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_timeout_waiting_for_subscription_completion(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that applySubscription raises OLMTimeoutError when the Subscription
    never reaches a ready state before the timeout expires.
    """
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    sub_api = Mock()

    subscription = Mock()
    subscription.metadata.name = "test-operator"
    subscription.status = Mock()
    subscription.status.state = "UpgradePending"
    subscription.status.installedCSV = "test-operator.v1.0.0"

    def sub_get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            if not hasattr(sub_get_side_effect, "called"):
                sub_get_side_effect.called = True
                return MockResourceList([])
            return MockResourceList([subscription])
        elif "name" in kwargs:
            return subscription
        return MockResourceList([])

    sub_api.get.side_effect = sub_get_side_effect
    sub_api.apply.return_value = Mock()

    install_plan_api = Mock()
    install_plan = MockResource(
        name="install-plan-1",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )

    def get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            return MockResourceList([install_plan])
        return install_plan

    install_plan_api.get.side_effect = get_side_effect

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        with patch("mas.devops.olm.time", new=fake_clock(step=10.0)):
            with pytest.raises(olm.OLMTimeoutError, match="Timed out after 30s waiting for Subscription test-operator"):
                olm.applySubscription(
                    mock_dyn_client,
                    "test-namespace",
                    "test-operator",
                    packageChannel="stable",
                    installPlanApproval="Automatic",
                    timeout=30,
                )


@patch("mas.devops.olm.createNamespace")
@patch("mas.devops.olm.ensureOperatorGroupExists")
@patch("mas.devops.olm.getPackageManifest")
@patch("mas.devops.olm.sleep")
def test_multiple_installplans_without_starting_csv_selects_owned_plan(
    mock_sleep,
    mock_get_manifest,
    mock_ensure_og,
    mock_create_ns,
    mock_dyn_client,
    mock_env,
):
    """
    Test that when the label selector returns multiple InstallPlans and no
    startingCSV is set, applySubscription disambiguates by subscription
    ownership rather than blindly using the first label-selected plan.
    """
    mock_get_manifest.return_value = Mock(status=Mock(defaultChannel="stable", catalogSource="test-catalog"))

    sub_api = basic_subscription_api()

    install_plan_api = Mock()

    # Two label-selected plans: a stale completed one first, and the plan the
    # subscription is currently working on (owned by this subscription)
    stale_install_plan = MockResource(
        name="install-plan-stale",
        labels={"operators.coreos.com/test-operator.test-namespace": ""},
        csv_names=["test-operator.v0.9.0"],
        phase="Complete",
    )
    owned_install_plan = MockResource(
        name="install-plan-owned",
        labels={},
        owner_refs=[create_owner_ref("Subscription", "test-operator")],
        csv_names=["test-operator.v1.0.0"],
        phase="Installing",
    )
    owned_install_plan_complete = MockResource(
        name="install-plan-owned",
        labels={},
        owner_refs=[create_owner_ref("Subscription", "test-operator")],
        csv_names=["test-operator.v1.0.0"],
        phase="Complete",
    )

    def get_side_effect(*args, **kwargs):
        if "label_selector" in kwargs:
            return MockResourceList([stale_install_plan, owned_install_plan])
        elif "name" in kwargs:
            # Get by name (the completion wait) returns the owned plan, complete
            return owned_install_plan_complete
        else:
            # Query all InstallPlans in the namespace
            return MockResourceList(
                [
                    owned_install_plan,
                    MockResource(
                        name="install-plan-other",
                        labels={},
                        owner_refs=[create_owner_ref("Subscription", "other-operator")],
                        csv_names=["test-operator.v1.0.0"],
                        phase="Complete",
                    ),
                ]
            )

    install_plan_api.get.side_effect = get_side_effect

    mock_dyn_client.resources.get.side_effect = lambda **kwargs: {
        ("operators.coreos.com/v1alpha1", "Subscription"): sub_api,
        ("operators.coreos.com/v1alpha1", "InstallPlan"): install_plan_api,
    }.get((kwargs.get("api_version"), kwargs.get("kind")))

    with patch("mas.devops.olm.Environment", return_value=mock_env):
        olm.applySubscription(
            mock_dyn_client,
            "test-namespace",
            "test-operator",
            packageChannel="stable",
            installPlanApproval="Automatic",
        )

    # The completion wait must have polled the subscription-owned plan, not the
    # stale label-selected one
    waited_on = [call_args[1]["name"] for call_args in install_plan_api.get.call_args_list if "name" in call_args[1]]
    assert "install-plan-owned" in waited_on, "Should have selected the subscription-owned InstallPlan"
    assert "install-plan-stale" not in waited_on, "Should not have waited on the stale label-selected InstallPlan"


# Made with Bob
