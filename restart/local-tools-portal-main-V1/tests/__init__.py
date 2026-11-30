"""Package tests establish isolation before importing settings or the app."""
from deploy.test_environment import initialize_test_environment

ISOLATED_ROOT = initialize_test_environment()
