# *****************************************************************************
# Copyright (c) 2026 IBM Corporation and other Contributors.
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Eclipse Public License v1.0
# which accompanies this distribution, and is available at
# http://www.eclipse.org/legal/epl-v10.html
#
# *****************************************************************************

import os
from types import SimpleNamespace

from ibm_cloud_sdk_core.api_exception import ApiException
from ibm_cloud_sdk_core.authenticators import IAMAuthenticator
from ibm_secrets_manager_sdk.secrets_manager_v2 import SecretPrototype, SecretsManagerV2


class SecretsManagerException(Exception):
    """Exception raised for IBM Cloud Secrets Manager errors."""

    pass


class SecretsManagerUtil:
    """
    Minimal IBM Cloud Secrets Manager client used to read and write the rotating Slack installation.

    Authenticates with an IBM Cloud API key (IBMCLOUD_APIKEY unless one is supplied).
    """

    def __init__(self, instanceId: str, region: str = "us-south", apiKey: str = None):
        """
        Parameters:
            instanceId (str): Secrets Manager instance ID
            region (str, optional): IBM Cloud region of the instance. Defaults to "us-south".
            apiKey (str, optional): IBM Cloud API key. Defaults to the IBMCLOUD_APIKEY environment variable.
        """
        self._serviceUrl = SecretsManagerV2.construct_service_url(instance_id=instanceId, region=region)
        self._apiKey = apiKey
        self._service = None

    @property
    def apiKey(self) -> str:
        """
        Get the IBM Cloud API key.

        Raises:
            SecretsManagerException: If no API key was supplied and IBMCLOUD_APIKEY is not set
        """
        if not self._apiKey:
            self._apiKey = os.getenv("IBMCLOUD_APIKEY")
            if not self._apiKey:
                raise SecretsManagerException("IBMCLOUD_APIKEY is not set")
        return self._apiKey

    @property
    def secretsManagerService(self) -> SecretsManagerV2:
        """Get the Secrets Manager service client, created on first use with retries enabled."""
        if self._service is None:
            self._service = SecretsManagerV2(authenticator=IAMAuthenticator(self.apiKey))
            self._service.set_service_url(self._serviceUrl)
            # "Too Many Requests" (429) responses have been seen, so retry
            self._service.enable_retries()
        return self._service

    def getSecretGroupIdFromName(self, secretGroupName: str) -> str:
        """
        Get a secret group ID from its name.

        Raises:
            SecretsManagerException: If the secret group is not found
        """
        groups = self.secretsManagerService.list_secret_groups().result["secret_groups"]
        for group in groups:
            if group["name"] == secretGroupName:
                return group["id"]
        raise SecretsManagerException(f"Secret group {secretGroupName} was not found, we found {[g['name'] for g in groups]}")

    def createSecret(self, secret: SecretPrototype) -> SimpleNamespace:
        """Create a secret and return its details."""
        return SimpleNamespace(**self.secretsManagerService.create_secret(secret).get_result())

    def getSecret(self, secretGroupName: str, secretName: str, secretType: str = "arbitrary") -> SimpleNamespace | None:
        """
        Get a secret by name and type.

        Returns:
            SimpleNamespace | None: The secret details, None if the secret does not exist

        Raises:
            ApiException: If the API returns an error other than 404
        """
        try:
            response = self.secretsManagerService.get_secret_by_name_type(secret_type=secretType, name=secretName, secret_group_name=secretGroupName)
            return SimpleNamespace(**response.get_result())
        except ApiException as e:
            if e.status_code == 404:
                return None
            raise
