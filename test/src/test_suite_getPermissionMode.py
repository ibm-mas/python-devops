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
Unit tests for getPermissionMode() function in mas.devops.mas.suite

Tests the mode detection logic that determines whether MAS is installed with:
- cluster mode (ClusterRoles exist)
- namespaced mode (non-essential Roles in openshift-marketplace exist)
- minimal mode (only essential Roles exist)
"""

import pytest
from unittest.mock import Mock
from kubernetes.dynamic.exceptions import NotFoundError

from mas.devops.mas.suite import getPermissionMode


class TestGetPermissionMode:
    """Unit tests for getPermissionMode() function"""

    def setup_method(self):
        """Set up test fixtures"""
        self.dynClient = Mock()
        self.instanceId = "test-instance"

    def test_detects_cluster_mode_when_clusterrole_exists(self):
        """Test that cluster mode is detected when ClusterRole exists"""
        # Setup mocks
        clusterRoleAPI = Mock()
        clusterRoleAPI.get = Mock(return_value={"metadata": {"name": "mas:test-instance:core:coreapi"}})

        self.dynClient.resources.get = Mock(return_value=clusterRoleAPI)

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify
        assert result == "cluster"
        clusterRoleAPI.get.assert_called_once_with(name="mas:test-instance:core:coreapi")

    def test_detects_namespaced_mode_when_marketplace_role_exists(self):
        """Test that namespaced mode is detected when openshift-marketplace Role exists"""
        # Setup mocks
        clusterRoleAPI = Mock()
        clusterRoleAPI.get = Mock(side_effect=NotFoundError(Mock()))

        roleAPI = Mock()
        roleAPI.get = Mock(return_value={"metadata": {"name": "mas:test-instance:core:coreapi:openshift-marketplace"}})

        # Return different mocks based on kind
        def get_resource(api_version, kind):
            if kind == "ClusterRole":
                return clusterRoleAPI
            elif kind == "Role":
                return roleAPI

        self.dynClient.resources.get = Mock(side_effect=get_resource)

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify
        assert result == "namespaced"
        roleAPI.get.assert_called_once_with(name="mas:test-instance:core:coreapi:openshift-marketplace", namespace="openshift-marketplace")

    def test_detects_minimal_mode_when_only_essential_roles_exist(self):
        """Test that minimal mode is detected when only essential Roles exist"""
        # Setup mocks
        clusterRoleAPI = Mock()
        clusterRoleAPI.get = Mock(side_effect=NotFoundError(Mock()))

        roleAPI = Mock()
        # First call (marketplace) fails, second call (essential) succeeds
        roleAPI.get = Mock(
            side_effect=[
                NotFoundError(Mock()),  # openshift-marketplace role not found
                {"metadata": {"name": "mas:test-instance:core:suite:manage:essential"}},  # essential role found
            ]
        )

        # Return different mocks based on kind
        def get_resource(api_version, kind):
            if kind == "ClusterRole":
                return clusterRoleAPI
            elif kind == "Role":
                return roleAPI

        self.dynClient.resources.get = Mock(side_effect=get_resource)

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify
        assert result == "minimal"
        # Should have checked marketplace first, then essential role
        assert roleAPI.get.call_count == 2

    def test_returns_none_when_no_rbac_resources_found(self):
        """Test that None is returned when no RBAC resources are found"""
        # Setup mocks - all lookups fail
        clusterRoleAPI = Mock()
        clusterRoleAPI.get = Mock(side_effect=NotFoundError(Mock()))

        roleAPI = Mock()
        roleAPI.get = Mock(side_effect=NotFoundError(Mock()))

        # Return different mocks based on kind
        def get_resource(api_version, kind):
            if kind == "ClusterRole":
                return clusterRoleAPI
            elif kind == "Role":
                return roleAPI

        self.dynClient.resources.get = Mock(side_effect=get_resource)

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify
        assert result is None

    def test_cluster_mode_takes_precedence_over_namespaced(self):
        """Test that cluster mode is detected even if namespaced roles also exist"""
        # Setup mocks - ClusterRole exists (should return immediately)
        clusterRoleAPI = Mock()
        clusterRoleAPI.get = Mock(return_value={"metadata": {"name": "mas:test-instance:core:coreapi"}})

        roleAPI = Mock()
        # This should never be called because ClusterRole was found
        roleAPI.get = Mock(return_value={"metadata": {"name": "should-not-be-called"}})

        # Return different mocks based on kind
        def get_resource(api_version, kind):
            if kind == "ClusterRole":
                return clusterRoleAPI
            elif kind == "Role":
                return roleAPI

        self.dynClient.resources.get = Mock(side_effect=get_resource)

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify
        assert result == "cluster"
        # Role API should not have been called at all
        roleAPI.get.assert_not_called()

    def test_handles_resource_not_found_error(self):
        """Test that function handles ResourceNotFoundError gracefully"""
        from kubernetes.dynamic.exceptions import ResourceNotFoundError

        # Setup mocks - raise ResourceNotFoundError when getting API resource
        self.dynClient.resources.get = Mock(side_effect=ResourceNotFoundError(Mock()))

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify - should return None on ResourceNotFoundError
        assert result is None

    def test_handles_unauthorized_error(self):
        """Test that function handles UnauthorizedError gracefully"""
        from kubernetes.dynamic.exceptions import UnauthorizedError

        # Setup mocks - raise UnauthorizedError when getting API resource
        mock_response = Mock()
        mock_response.status = 403
        mock_response.reason = "Forbidden"
        self.dynClient.resources.get = Mock(side_effect=UnauthorizedError(mock_response))

        # Call function
        result = getPermissionMode(self.dynClient, self.instanceId)

        # Verify - should return None on UnauthorizedError
        assert result is None


if __name__ == "__main__":
    pytest.main([__file__, "-v"])

# Made with Bob
