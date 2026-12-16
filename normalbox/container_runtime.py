"""The runtime of the containers that normalbox starts."""

# A program in the box chooses the environment variables of the image of the
# box, and the default runtime of the daemon can be one that acts on them.
CONTAINER_RUNTIME = "runc"
