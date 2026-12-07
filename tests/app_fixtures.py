"""Holds the apps that the tests share."""

from unittest import mock

from normalbox.features.base import App, FeatureRegistry, UnscopedFeature
from normalbox.realm import Realm


class FakeApp(App):
    """An app with a command and URLs of its own, so that a test sees where they come from."""

    def command(self):
        return ("/usr/local/bin/fake-app", "--fake")

    def window_url(self, port):
        return f"http://localhost:{port}/window/"

    def token_url(self, *, port, token):
        return f"http://localhost:{port}/token/{token}"

    def responds(self, *, port, token):
        raise AssertionError("the test checks no response")


def mock_app(*, responds=False):
    """Returns a mock of an app whose check of the response returns `responds`."""
    app = mock.Mock(spec=App)
    app.responds.return_value = responds
    return app


def registry_with_app(app):
    """Returns a registry whose only feature, fake-app, has `app`."""

    class FakeAppUnscopedFeature(UnscopedFeature):
        name = "fake-app"
        allowed_initiators = frozenset({Realm.HOST})

        def app(self):
            return app

    return FeatureRegistry(feature_factories=[FakeAppUnscopedFeature], integrations=[])
