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
Slack authentication backed by IBM Cloud Secrets Manager.

The Slack bot token rotates (it lives for 12 hours), so it is stored as an ``arbitrary`` secret named
``{app}-slack-install`` in the application's secret group and every process reads the current value
from there. The token is rotated, and the rotated installation written back, when it is within
ROTATION_WINDOW_MINUTES of expiry. The Slack client ID and secret needed to rotate come from the
SLACK_CLIENT_ID / SLACK_CLIENT_SECRET environment variables or the ``{app}-slack-client-id`` /
``-client-secret`` secrets.

Environment:
    SLACK_APP_NAME: Application name, e.g. "majel" (also the default secret group)
    IBM_SECRETS_MANAGER_INSTANCE_ID: Secrets Manager instance, enables this flow
    IBM_SECRETS_MANAGER_REGION: Region of the instance, defaults to "us-south"
    IBM_SECRETS_MANAGER_SECRET_GROUP: Secret group, defaults to the lowercase application name
    IBMCLOUD_APIKEY: API key used to log in to Secrets Manager
    SLACK_REFRESH_TOKEN: Single-use refresh token, only used to seed an empty store
"""

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Dict, Optional

from ibm_secrets_manager_sdk.secrets_manager_v2 import ArbitrarySecretPrototype, ArbitrarySecretVersionPrototype
from slack_sdk import WebClient
from slack_sdk.errors import SlackApiError
from slack_sdk.oauth.installation_store import Installation, InstallationStore
from slack_sdk.oauth.token_rotation import TokenRotator

from mas.devops.secretsmanager import SecretsManagerUtil

logger = logging.getLogger(__name__)

# Rotate when the bot token has less than this many minutes left (Slack tokens live 12 hours)
ROTATION_WINDOW_MINUTES = 120

# Installation attributes persisted in the secret payload
PERSISTED_FIELDS = (
    "app_id",
    "enterprise_id",
    "enterprise_name",
    "enterprise_url",
    "team_id",
    "team_name",
    "bot_token",
    "bot_id",
    "bot_user_id",
    "bot_scopes",
    "bot_refresh_token",
    "bot_token_expires_at",
    "user_id",
    "user_token",
    "user_scopes",
    "user_refresh_token",
    "user_token_expires_at",
    "incoming_webhook_url",
    "incoming_webhook_channel",
    "incoming_webhook_channel_id",
    "incoming_webhook_configuration_url",
    "is_enterprise_install",
    "token_type",
    "installed_at",
)


def isSlackConfigured() -> bool:
    """
    Check whether Slack notifications are enabled: a channel plus either a static token or Secrets Manager.

    Returns:
        bool: True if SLACK_CHANNEL is set and so is SLACK_TOKEN or IBM_SECRETS_MANAGER_INSTANCE_ID
    """
    return bool(os.getenv("SLACK_CHANNEL")) and bool(os.getenv("SLACK_TOKEN") or os.getenv("IBM_SECRETS_MANAGER_INSTANCE_ID"))


@dataclass
class SlackCredentials:
    """Slack application credentials, None for values that could not be found."""

    clientId: Optional[str]
    clientSecret: Optional[str]


def getSecretGroupName(appName: str) -> str:
    """Get the secret group holding an application's Slack secrets."""
    return os.getenv("IBM_SECRETS_MANAGER_SECRET_GROUP") or appName.lower()


def getSlackCredentials(appName: str, secretsManager: SecretsManagerUtil) -> SlackCredentials:
    """
    Resolve the Slack client ID and secret, from the environment first and then Secrets Manager.

    Parameters:
        appName (str): Application name, e.g. "majel"
        secretsManager (SecretsManagerUtil): Secrets Manager client

    Returns:
        SlackCredentials: The resolved credentials
    """

    def _resolve(envVar: str, suffix: str) -> Optional[str]:
        value = os.getenv(envVar)
        if value:
            return value
        secret = secretsManager.getSecret(getSecretGroupName(appName), f"{appName.lower()}-slack-{suffix}")
        return secret.payload.strip() if secret is not None else None

    return SlackCredentials(clientId=_resolve("SLACK_CLIENT_ID", "client-id"), clientSecret=_resolve("SLACK_CLIENT_SECRET", "client-secret"))


class IBMSecretsManagerInstallationStore(InstallationStore):
    """
    Slack InstallationStore holding the single installation as an arbitrary secret in Secrets Manager.

    Enterprise, team and user ids passed to the methods are ignored. Installations whose bot token is
    not close to expiry are cached in memory for the life of the process.
    """

    def __init__(self, secretsManager: SecretsManagerUtil, secretGroupName: str, secretName: str):
        self.secretsManager = secretsManager
        self.secretGroupName = secretGroupName
        self.secretName = secretName
        self._cache: Dict[str, Installation] = {}

    @staticmethod
    def isFresh(installation: Installation) -> bool:
        """Check that the bot token has more than ROTATION_WINDOW_MINUTES left."""
        expiresAt = installation.bot_token_expires_at
        return expiresAt is None or expiresAt - time.time() > ROTATION_WINDOW_MINUTES * 60

    def save(self, installation: Installation):
        """Create the secret, or add a new version to it, holding the installation."""
        data = {field: getattr(installation, field) for field in PERSISTED_FIELDS if getattr(installation, field, None) is not None}
        payload = json.dumps(data)
        existing = self.secretsManager.getSecret(self.secretGroupName, self.secretName)
        if existing is None:
            groupId = self.secretsManager.getSecretGroupIdFromName(self.secretGroupName)
            self.secretsManager.createSecret(ArbitrarySecretPrototype(name=self.secretName, secret_type="arbitrary", payload=payload, secret_group_id=groupId))
        else:
            self.secretsManager.secretsManagerService.create_secret_version(
                secret_id=existing.id, secret_version_prototype=ArbitrarySecretVersionPrototype(payload=payload)
            )
        self._cache[self.secretName] = installation

    def find_installation(
        self, *, enterprise_id: Optional[str], team_id: Optional[str], user_id: Optional[str] = None, is_enterprise_install: Optional[bool] = False
    ) -> Optional[Installation]:
        """Load the installation, None if the secret does not exist."""
        cached = self._cache.get(self.secretName)
        if cached is not None and self.isFresh(cached):
            return cached
        secret = self.secretsManager.getSecret(self.secretGroupName, self.secretName)
        if secret is None:
            self._cache.pop(self.secretName, None)
            return None
        data = json.loads(secret.payload)
        data.setdefault("user_id", data.get("bot_user_id"))
        installation = Installation(**data)
        self._cache[self.secretName] = installation
        return installation

    def find_bot(self, *, enterprise_id: Optional[str], team_id: Optional[str], is_enterprise_install: Optional[bool] = False):
        """Load the bot of the installation."""
        installation = self.find_installation(enterprise_id=enterprise_id, team_id=team_id)
        return installation.to_bot() if installation is not None else None


def seedSlackInstallation(store: InstallationStore, clientId: str, clientSecret: str, refreshToken: str) -> Installation:
    """
    Exchange a single-use Slack refresh token for an installation and save it.

    Only call this to bootstrap a store that does not yet hold an installation.
    """
    response = WebClient().oauth_v2_access(client_id=clientId, client_secret=clientSecret, grant_type="refresh_token", refresh_token=refreshToken)
    team = response.get("team") or {}
    enterprise = response.get("enterprise") or {}
    botUserId = response.get("bot_user_id")
    installation = Installation(
        app_id=response.get("app_id"),
        enterprise_id=enterprise.get("id"),
        enterprise_name=enterprise.get("name"),
        team_id=team.get("id"),
        team_name=team.get("name"),
        bot_token=response.get("access_token"),
        bot_user_id=botUserId,
        bot_scopes=response.get("scope", ""),
        bot_refresh_token=response.get("refresh_token"),
        bot_token_expires_in=response.get("expires_in"),
        user_id=botUserId,
        is_enterprise_install=response.get("is_enterprise_install", False),
        token_type=response.get("token_type"),
    )
    store.save(installation)
    logger.info(f"Seeded Slack installation for team {installation.team_id}")
    return installation


def getSlackClientFromStore(store: IBMSecretsManagerInstallationStore, clientId: Optional[str], clientSecret: Optional[str]) -> WebClient:
    """
    Return a WebClient with a current bot token, rotating the token when it is near expiry.

    Refresh tokens are single-use, so if another process rotates at the same moment our rotation can
    fail. In that case the installation is re-read and the token the other process saved is used.

    Raises:
        RuntimeError: If the store holds no installation
        SlackApiError: If rotation fails and no fresher token has been saved by another process
    """
    installation = store.find_installation(enterprise_id=None, team_id=None)
    if installation is None:
        raise RuntimeError("No Slack installation found, seed the store with SLACK_REFRESH_TOKEN")

    if clientId and clientSecret and not store.isFresh(installation):
        rotator = TokenRotator(client_id=clientId, client_secret=clientSecret)
        try:
            rotated = rotator.perform_token_rotation(installation=installation, minutes_before_expiration=ROTATION_WINDOW_MINUTES)
        except SlackApiError as e:
            logger.warning(f"Slack token rotation failed ({e}), checking whether another process already rotated it")
            latest = store.find_installation(enterprise_id=None, team_id=None)
            if latest is None or not store.isFresh(latest):
                raise
            return WebClient(token=latest.bot_token)
        if rotated is not None:
            store.save(rotated)
            installation = rotated
            logger.info(f"Rotated Slack bot token for team {installation.team_id}")

    return WebClient(token=installation.bot_token)


# One store per process, the client itself is rebuilt on each call so that rotation is picked up
_store: Optional[IBMSecretsManagerInstallationStore] = None
_credentials: Optional[SlackCredentials] = None


def getSlackClient() -> WebClient:
    """
    Get a Slack WebClient authenticated with the rotating bot token held in Secrets Manager.

    Raises:
        RuntimeError: If SLACK_APP_NAME is not set, or the installation cannot be found or rotated
    """
    global _store, _credentials
    if _store is None:
        appName = os.getenv("SLACK_APP_NAME") or os.getenv("IBM_SECRETS_MANAGER_SECRET_GROUP")
        if not appName:
            raise RuntimeError("SLACK_APP_NAME is not set, it locates the Slack installation in Secrets Manager")

        secretsManager = SecretsManagerUtil(os.environ["IBM_SECRETS_MANAGER_INSTANCE_ID"], os.getenv("IBM_SECRETS_MANAGER_REGION", "us-south"))
        _store = IBMSecretsManagerInstallationStore(secretsManager, getSecretGroupName(appName), f"{appName.lower()}-slack-install")
        _credentials = getSlackCredentials(appName, secretsManager)

        refreshToken = os.getenv("SLACK_REFRESH_TOKEN")
        if refreshToken and _store.find_installation(enterprise_id=None, team_id=None) is None:
            if not (_credentials.clientId and _credentials.clientSecret):
                raise RuntimeError(
                    f"Slack client id and secret are required to seed the installation, set {appName.lower()}-slack-client-id and -client-secret"
                )
            seedSlackInstallation(_store, _credentials.clientId, _credentials.clientSecret, refreshToken)

    return getSlackClientFromStore(_store, _credentials.clientId, _credentials.clientSecret)
