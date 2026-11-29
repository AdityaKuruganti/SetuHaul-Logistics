"""Prints the `[driver]` extra of pyproject.toml (one requirement per line) so the driver image installs exactly that,
without installing the setuhaul package or its database driver. Used only by docker/driver.Dockerfile."""
import tomllib

with open("pyproject.toml", "rb") as f:
    print("\n".join(tomllib.load(f)["project"]["optional-dependencies"]["driver"]))
