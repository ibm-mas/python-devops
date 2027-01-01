# *****************************************************************************
# Copyright (c) 2026 IBM Corporation and other Contributors.
#
# All rights reserved. This program and the accompanying materials
# are made available under the terms of the Eclipse Public License v1.0
# which accompanies this distribution, and is available at
# http://www.eclipse.org/legal/epl-v10.html
#
# *****************************************************************************

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from slack_sdk.errors import SlackApiError
from slack_sdk.oauth.installation_store import Installation

from mas.devops import slackauth
from mas.devops.slack import SlackUtil
from mas.devops.slackauth import IBMSecretsManagerInstallationStore, getSlackClientFromStore, isSlackConfigured
from mas.devops.tekton import _slackSecretsManagerData, prepareInstallSecrets, prepareUpdateSecrets

SM_ENV = [
    "SLACK_TOKEN",
    "SLACK_CHANNEL",
    "SLACK_APP_NAME",
    "IBM_SECRETS_MANAGER_INSTANCE_ID",
    "IBM_SECRETS_MANAGER_REGION",
    "IBM_SECRETS_MANAGER_SECRET_GROUP",
    "IBMCLOUD_APIKEY",
]


@pytest.fixture(autouse=True)
def cleanEnv(monkeypatch):
    for name in SM_ENV:
        monkeypatch.delenv(name, raising=False)
    SlackUtil._client = None
    slackauth._store = None
    slackauth._credentials = None
    yield
    SlackUtil._client = None


def installation(expiresInSeconds: int, token: str = "xoxb-current") -> Installation:
    return Installation(
        app_id="A1",
        team_id="T1",
        bot_token=token,
        bot_refresh_token="xoxe-1",
        bot_token_expires_at=int(time.time()) + expiresInSeconds,
        bot_user_id="U1",
        user_id="U1",
    )


def storeHolding(*installations) -> IBMSecretsManagerInstallationStore:
    """A store whose Secrets Manager returns each installation in turn on successive reads."""
    secretsManager = MagicMock()
    secretsManager.getSecret.side_effect = [
        SimpleNamespace(id="id1", payload=json.dumps({k: getattr(i, k) for k in slackauth.PERSISTED_FIELDS if getattr(i, k, None) is not None}))
        for i in installations
    ]
    return IBMSecretsManagerInstallationStore(secretsManager, "majel", "majel-slack-install")


class TestIsSlackConfigured:
    def test_nothing_set(self):
        assert isSlackConfigured() is False

    def test_channel_only(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL", "chan")
        assert isSlackConfigured() is False

    def test_token_only(self, monkeypatch):
        monkeypatch.setenv("SLACK_TOKEN", "xoxb")
        assert isSlackConfigured() is False

    def test_channel_and_token(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL", "chan")
        monkeypatch.setenv("SLACK_TOKEN", "xoxb")
        assert isSlackConfigured() is True

    def test_channel_and_secrets_manager(self, monkeypatch):
        monkeypatch.setenv("SLACK_CHANNEL", "chan")
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        assert isSlackConfigured() is True


class TestSlackUtilClient:
    def test_static_token_wins(self, monkeypatch):
        monkeypatch.setenv("SLACK_TOKEN", "xoxb-static")
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        with patch("mas.devops.slack.getSlackClient") as getClient:
            assert SlackUtil.client.token == "xoxb-static"
            getClient.assert_not_called()

    def test_empty_token_falls_back_to_secrets_manager(self, monkeypatch):
        monkeypatch.setenv("SLACK_TOKEN", "")
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        with patch("mas.devops.slack.getSlackClient", return_value="rotating") as getClient:
            assert SlackUtil.client == "rotating"
            getClient.assert_called_once()

    def test_secrets_manager_client_is_not_cached(self, monkeypatch):
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        with patch("mas.devops.slack.getSlackClient", side_effect=["one", "two"]):
            assert SlackUtil.client == "one"
            assert SlackUtil.client == "two"

    def test_nothing_configured(self):
        with pytest.raises(Exception, match="IBM_SECRETS_MANAGER_INSTANCE_ID is not configured"):
            SlackUtil.client


class TestRotation:
    def test_fresh_token_is_used_without_rotation(self):
        store = storeHolding(installation(5 * 3600))
        with patch("mas.devops.slackauth.TokenRotator") as rotator:
            client = getSlackClientFromStore(store, "cid", "csecret")
        assert client.token == "xoxb-current"
        rotator.assert_not_called()

    def test_near_expiry_token_is_rotated_and_saved(self):
        # Second read is save() looking up the existing secret
        store = storeHolding(installation(30 * 60), installation(30 * 60))
        rotated = installation(12 * 3600, token="xoxb-rotated")
        with patch("mas.devops.slackauth.TokenRotator") as rotator:
            rotator.return_value.perform_token_rotation.return_value = rotated
            client = getSlackClientFromStore(store, "cid", "csecret")
        assert client.token == "xoxb-rotated"
        # Saved as a new version of the existing secret
        store.secretsManager.secretsManagerService.create_secret_version.assert_called_once()

    def test_failed_rotation_uses_token_saved_by_another_process(self):
        # First read is stale, second read (after the failed rotation) is what the other process saved
        store = storeHolding(installation(30 * 60), installation(12 * 3600, token="xoxb-from-other-process"))
        with patch("mas.devops.slackauth.TokenRotator") as rotator:
            rotator.return_value.perform_token_rotation.side_effect = SlackApiError("failed", {"error": "invalid_refresh_token"})
            client = getSlackClientFromStore(store, "cid", "csecret")
        assert client.token == "xoxb-from-other-process"

    def test_failed_rotation_with_no_newer_token_raises(self):
        store = storeHolding(installation(30 * 60), installation(30 * 60))
        with patch("mas.devops.slackauth.TokenRotator") as rotator:
            rotator.return_value.perform_token_rotation.side_effect = SlackApiError("failed", {"error": "invalid_refresh_token"})
            with pytest.raises(SlackApiError):
                getSlackClientFromStore(store, "cid", "csecret")

    def test_no_installation_raises(self):
        secretsManager = MagicMock()
        secretsManager.getSecret.return_value = None
        store = IBMSecretsManagerInstallationStore(secretsManager, "majel", "majel-slack-install")
        with pytest.raises(RuntimeError, match="No Slack installation found"):
            getSlackClientFromStore(store, "cid", "csecret")


class TestSlackSecretsManagerData:
    def decode(self, data):
        return {k: base64.b64decode(v).decode() for k, v in data.items()}

    def test_nothing_without_secrets_manager(self, monkeypatch):
        monkeypatch.setenv("IBMCLOUD_APIKEY", "key-from-env")  # pragma: allowlist secret
        assert _slackSecretsManagerData() == {}

    def test_user_apikey_without_secrets_manager(self):
        assert self.decode(_slackSecretsManagerData("user-key")) == {"IBMCLOUD_APIKEY": "user-key"}  # pragma: allowlist secret

    def test_secrets_manager_settings_from_env(self, monkeypatch):
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        monkeypatch.setenv("SLACK_APP_NAME", "majel")
        monkeypatch.setenv("IBMCLOUD_APIKEY", "key-from-env")  # pragma: allowlist secret
        assert self.decode(_slackSecretsManagerData()) == {
            "IBM_SECRETS_MANAGER_INSTANCE_ID": "abc",
            "SLACK_APP_NAME": "majel",
            "IBMCLOUD_APIKEY": "key-from-env",  # pragma: allowlist secret
        }

    def test_user_apikey_wins_over_env(self, monkeypatch):
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        monkeypatch.setenv("IBMCLOUD_APIKEY", "key-from-env")  # pragma: allowlist secret
        assert self.decode(_slackSecretsManagerData("user-key"))["IBMCLOUD_APIKEY"] == "user-key"  # pragma: allowlist secret


def createdSlackSecret(secretsAPI):
    for call in secretsAPI.create.call_args_list:
        body = call.kwargs["body"]
        if body["metadata"]["name"] == "mas-devops-slack":
            return {k: base64.b64decode(v).decode() for k, v in body["data"].items()}
    return None


class TestPrepareSecrets:
    def dynClient(self):
        dynClient = MagicMock()
        secretsAPI = MagicMock()
        dynClient.resources.get.return_value = secretsAPI
        return dynClient, secretsAPI

    def test_install_secret_has_secrets_manager_settings(self, monkeypatch):
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        monkeypatch.setenv("SLACK_APP_NAME", "majel")
        monkeypatch.setenv("IBMCLOUD_APIKEY", "key-from-env")  # pragma: allowlist secret
        dynClient, secretsAPI = self.dynClient()
        prepareInstallSecrets(dynClient, "mas-inst1-pipelines", slack_channel="chan")
        assert createdSlackSecret(secretsAPI) == {
            "MAS_INSTANCE_ID": "inst1",
            "SLACK_CHANNEL": "chan",
            "IBM_SECRETS_MANAGER_INSTANCE_ID": "abc",
            "SLACK_APP_NAME": "majel",
            "IBMCLOUD_APIKEY": "key-from-env",  # pragma: allowlist secret
        }

    def test_install_secret_unchanged_without_secrets_manager(self):
        dynClient, secretsAPI = self.dynClient()
        prepareInstallSecrets(dynClient, "mas-inst1-pipelines", slack_token="xoxb", slack_channel="chan")
        assert createdSlackSecret(secretsAPI) == {"MAS_INSTANCE_ID": "inst1", "SLACK_TOKEN": "xoxb", "SLACK_CHANNEL": "chan"}

    def test_install_secret_keeps_user_apikey(self):
        dynClient, secretsAPI = self.dynClient()
        prepareInstallSecrets(dynClient, "mas-inst1-pipelines", ibmcloud_apikey="user-key")  # pragma: allowlist secret
        assert createdSlackSecret(secretsAPI) == {"MAS_INSTANCE_ID": "inst1", "IBMCLOUD_APIKEY": "user-key"}  # pragma: allowlist secret

    def test_update_secret_created_with_secrets_manager_and_channel(self, monkeypatch):
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        monkeypatch.setenv("IBMCLOUD_APIKEY", "key-from-env")  # pragma: allowlist secret
        dynClient, secretsAPI = self.dynClient()
        prepareUpdateSecrets(dynClient, slack_channel="chan")
        assert createdSlackSecret(secretsAPI) == {
            "SLACK_CHANNEL": "chan",
            "IBM_SECRETS_MANAGER_INSTANCE_ID": "abc",
            "IBMCLOUD_APIKEY": "key-from-env",  # pragma: allowlist secret
        }

    def test_update_secret_skipped_without_channel(self, monkeypatch):
        monkeypatch.setenv("IBM_SECRETS_MANAGER_INSTANCE_ID", "abc")
        dynClient, secretsAPI = self.dynClient()
        prepareUpdateSecrets(dynClient)
        assert createdSlackSecret(secretsAPI) is None

    def test_update_secret_skipped_without_token_or_secrets_manager(self):
        dynClient, secretsAPI = self.dynClient()
        prepareUpdateSecrets(dynClient, slack_channel="chan")
        assert createdSlackSecret(secretsAPI) is None
