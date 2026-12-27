# Shared pytest setup.
#
# The unit tests and the auth/API-flow tests are self-contained (they build
# their own TestClient). The remaining integration tests define their own
# fixtures. So there's nothing global to wire up here yet.
