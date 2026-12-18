"""A DockerClient for the tests that check which client a unit runs `docker` through."""

from normalbox.docker_client import DockerClient

# The environment differs from the one of the client that
# prepare_docker_client() returns, so a comparison tells the 2 clients apart.
TEST_DOCKER_CLIENT = DockerClient(environment={"DOCKER_HOST": "unix:///docker-of-the-test"})
