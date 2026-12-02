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
Unit tests for getInstalledApps() in mas.devops.mas.apps

getInstalledApps() always includes "core".  A 403 must be raised to the caller rather than being treated as
"no other apps installed", otherwise the list used to build a "mas pre-install --apps" command is silently incomplete.
"""

import pytest
from unittest.mock import Mock, patch
from kubernetes.client.rest import ApiException
from kubernetes.dynamic.exceptions import ForbiddenError

from mas.devops.mas.apps import getInstalledApps


def _forbidden() -> ForbiddenError:
    return ForbiddenError(ApiException(status=403, reason="Forbidden"))


def test_returns_core_plus_apps_with_subscriptions():
    with patch("mas.devops.mas.apps.getAppsSubscriptionChannel", return_value=[{"appId": "iot", "channel": "9.2.x"}, {"appId": "manage", "channel": "9.2.x"}]):
        assert getInstalledApps(Mock(), "inst1") == ["core", "iot", "manage"]


def test_returns_core_only_when_no_apps_have_subscriptions():
    with patch("mas.devops.mas.apps.getAppsSubscriptionChannel", return_value=[]):
        assert getInstalledApps(Mock(), "inst1") == ["core"]


def test_forbidden_is_raised(caplog):
    with patch("mas.devops.mas.apps.getAppsSubscriptionChannel", side_effect=_forbidden()):
        with caplog.at_level("WARNING", logger="mas.devops.mas.apps"):
            with pytest.raises(ForbiddenError):
                getInstalledApps(Mock(), "inst1")

    # The log must say it was a 403, not just the generic "could not query" message
    assert any("Forbidden (403)" in r.getMessage() and "inst1" in r.getMessage() for r in caplog.records)
    assert not any("Could not query app subscriptions" in r.getMessage() for r in caplog.records)


def test_other_errors_still_fall_back_to_core():
    with patch("mas.devops.mas.apps.getAppsSubscriptionChannel", side_effect=RuntimeError("boom")):
        assert getInstalledApps(Mock(), "inst1") == ["core"]
