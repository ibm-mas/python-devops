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
Unit tests for the MAS suite helper functions: updateIBMEntitlementKey, getMasChannel,
isAirgapInstall and getMasPublicClusterIssuer.

These tests mock up the DynamicClient and its resource APIs rather than use real
resources: relying on a live OpenShift server has proven problematic. The
entitlement secret is still rendered through the real Jinja2 templates (no
cluster interaction is involved in rendering), so the generated Docker config
is verified end to end.
"""

import base64
import json

from unittest.mock import Mock

from kubernetes.dynamic.exceptions import NotFoundError

from mas.devops import mas


class ResourceList:
    """Minimal stand-in for a Kubernetes resource list, providing just .items."""

    def __init__(self, items):
        self.items = items


def _notFoundError():
    """A NotFoundError constructible without a real API error.

    DynamicApiError's constructor reads .status/.reason/.body off its
    argument, so a Mock (whose auto-attributes supply them) is the cheapest
    stand-in for a real API error.
    """
    return NotFoundError(Mock())


def _raiseNotFound(*args, **kwargs):
    raise _notFoundError()


def makeClient(apis):
    """Build a mock DynamicClient mapping (api_version, kind) tuples to Mock APIs.

    Kinds not present in the map get an API whose get answers every query with
    an empty list.
    """
    client = Mock()

    def resourcesGet(**kwargs):
        api = apis.get((kwargs.get("api_version"), kwargs.get("kind")))
        if api is None:
            api = Mock()
            api.get.side_effect = lambda *args, **getKwargs: ResourceList([])
        return api

    client.resources.get.side_effect = resourcesGet
    return client


def makeSecretAPI(secret):
    """Mock v1 Secret API: lookups always miss (so applies take the create path)."""
    api = Mock()
    api.get.side_effect = _raiseNotFound
    api.create.return_value = secret
    return api


def dockerConfigFromCreateKwargs(createKwargs):
    """Decode the .dockerconfigjson from the body passed to Secret create."""
    body = createKwargs["body"]
    return json.loads(base64.b64decode(body["data"][".dockerconfigjson"]))


ARTIFACTORY_HOST = "docker-na-public.artifactory.swg-devops.com/wiotp-docker-local"


def test_entitlement():
    secret = Mock()
    secret.metadata.name = "ibm-entitlement"
    api = makeSecretAPI(secret)
    client = makeClient({("v1", "Secret"): api})

    result = mas.updateIBMEntitlementKey(client, "default", "testing-i", "not-a-real-password-i")

    assert result is secret
    assert result.metadata.name == "ibm-entitlement"

    _, kwargs = api.create.call_args
    assert kwargs["namespace"] == "default"
    body = kwargs["body"]
    assert body["kind"] == "Secret"
    assert body["type"] == "kubernetes.io/dockerconfigjson"
    assert body["metadata"]["name"] == "ibm-entitlement"

    dockerConfig = dockerConfigFromCreateKwargs(kwargs)
    auths = dockerConfig["auths"]
    assert auths["cp.icr.io/cp"]["username"] == "testing-i"
    assert auths["cp.icr.io/cp"]["password"] == "not-a-real-password-i"
    # Note: the template renders the Artifactory entries even when no Artifactory
    # credentials are provided (the None values pass its "is defined and != ''"
    # test), so their absence cannot be asserted here


def test_entitlement_with_artifactory():
    secret = Mock()
    secret.metadata.name = "ibm-entitlement"
    api = makeSecretAPI(secret)
    client = makeClient({("v1", "Secret"): api})

    result = mas.updateIBMEntitlementKey(
        client,
        "default",
        "testing-i",
        "not-a-real-password-i",
        "testing-a",
        "not-a-real-password-a",
    )

    assert result is secret
    assert result.metadata.name == "ibm-entitlement"

    _, kwargs = api.create.call_args
    dockerConfig = dockerConfigFromCreateKwargs(kwargs)
    auths = dockerConfig["auths"]
    assert auths["cp.icr.io/cp"]["username"] == "testing-i"
    assert auths["cp.icr.io/cp"]["password"] == "not-a-real-password-i"
    assert auths[ARTIFACTORY_HOST]["username"] == "testing-a"
    assert auths[ARTIFACTORY_HOST]["password"] == "not-a-real-password-a"


def test_entitlement_alt_name():
    secret = Mock()
    secret.metadata.name = "ibm-entitlement-key"
    api = makeSecretAPI(secret)
    client = makeClient({("v1", "Secret"): api})

    result = mas.updateIBMEntitlementKey(client, "default", "testing-i", "not-a-real-password-i", secretName="ibm-entitlement-key")

    assert result is secret
    assert result.metadata.name == "ibm-entitlement-key"

    _, kwargs = api.create.call_args
    assert kwargs["body"]["metadata"]["name"] == "ibm-entitlement-key"


def test_get_channel():
    subscriptionAPI = Mock()
    client = makeClient({("operators.coreos.com/v1alpha1", "Subscription"): subscriptionAPI})

    # No ibm-mas subscription in the mas-doesnotexist-core namespace
    subscriptionAPI.get.side_effect = lambda *args, **kwargs: ResourceList([])
    assert mas.getMasChannel(client, "doesnotexist") is None

    # An existing ibm-mas subscription reports its channel
    subscription = Mock()
    subscription.spec.channel = "9.0.x"
    subscriptionAPI.get.side_effect = lambda *args, **kwargs: ResourceList([subscription])
    assert mas.getMasChannel(client, "masdev") == "9.0.x"


def test_is_airgap_install():
    idmsAPI = Mock()
    icspAPI = Mock()
    client = makeClient(
        {
            ("config.openshift.io/v1", "ImageDigestMirrorSet"): idmsAPI,
            ("operator.openshift.io/v1alpha1", "ImageContentSourcePolicy"): icspAPI,
        }
    )

    # No MAS IDMS or ICSP configured: not an air-gap install
    idmsAPI.get.side_effect = lambda *args, **kwargs: ResourceList([])
    icspAPI.get.side_effect = _raiseNotFound
    assert mas.isAirgapInstall(client) is False
    assert mas.isAirgapInstall(client, checkICSP=False) is False
    assert mas.isAirgapInstall(client, checkICSP=True) is False

    # A MAS IDMS present: air-gap install detected
    idmsAPI.get.side_effect = lambda *args, **kwargs: ResourceList([Mock()])
    assert mas.isAirgapInstall(client) is True

    # A legacy ICSP present: air-gap install detected via checkICSP
    icspAPI.get.side_effect = lambda *args, **kwargs: Mock()
    assert mas.isAirgapInstall(client, checkICSP=True) is True


def test_get_mas_public_cluster_issuer():
    suitesAPI = Mock()
    client = makeClient({("core.mas.ibm.com/v1", "Suite"): suitesAPI})

    # Non-existent instance: no issuer
    suitesAPI.get.side_effect = _raiseNotFound
    assert mas.getMasPublicClusterIssuer(client, "doesnotexist") is None

    # A Suite without a custom issuer: the default issuer name is returned
    suitesAPI.get.side_effect = lambda *args, **kwargs: Mock(spec=[])
    assert mas.getMasPublicClusterIssuer(client, "masdev") == "mas-masdev-core-public-issuer"

    # A Suite with a custom issuer: the custom issuer name is returned
    suite = Mock()
    suite.spec.certificateIssuer.name = "custom-issuer"
    suitesAPI.get.side_effect = lambda *args, **kwargs: suite
    assert mas.getMasPublicClusterIssuer(client, "masdev") == "custom-issuer"
