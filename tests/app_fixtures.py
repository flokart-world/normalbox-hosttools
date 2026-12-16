from types import MappingProxyType
from unittest import mock

from normalbox.app_endpoint import AppEndpoint
from normalbox.features.base import App, NameEffect, UnscopedFeatureRegistry
from normalbox.realm import Realm
from tests.feature_fixtures import BareUnscopedFeature
from tests.trust_fixtures import scope_registry_globally

GATEWAY_PORT = 47100
ENDPOINT = AppEndpoint(app_host="my-ws.localhost", gateway_port=GATEWAY_PORT)


class FakeApp(App):
    """An app with a command and URLs that differ from those of VscodeApp.

    A test therefore sees where the command and the URLs come from.
    """

    def command(self):
        return ("/usr/local/bin/fake-app", "--fake")

    def window_url(self, endpoint):
        return f"{endpoint.app_url}window/"

    def token_url(self, *, endpoint, token):
        return f"{endpoint.app_url}token/{token}"

    def find_response_failure(self, *, endpoint, token):
        raise AssertionError("the test checks no response")


def mock_app(*, response_failure):
    app = mock.Mock(spec=App)
    app.find_response_failure.return_value = response_failure
    return app


def registry_with_app(app):

    class FakeAppUnscopedFeature(BareUnscopedFeature):
        name = "fake-app"
        name_effects_by_realm = MappingProxyType({Realm.HOST: NameEffect.ENABLES})

        def app(self):
            return app

    return scope_registry_globally(
        UnscopedFeatureRegistry(feature_factories=[FakeAppUnscopedFeature], integrations=[])
    )
