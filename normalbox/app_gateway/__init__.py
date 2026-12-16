"""The path from the profile of a workspace to its app and to the public addresses.

The app gateway has 2 parts. `relay` listens on the loopback interface of the
host, and it forwards the bytes of each connection of the profile to the
proxy. `proxy` is an HTTP proxy in a container of the project. The proxy
connects the host name of the app to the box, and each other destination only
at a public address.
"""
