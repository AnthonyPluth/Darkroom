import os

# ruleid: darkroom-infisical-one-caller
SIGN_IN = "/api/v1/auth/universal-auth/login"
# ruleid: darkroom-infisical-one-caller
SECRETS = "/api/v4/secrets?projectId=made-up"
# ruleid: darkroom-infisical-one-caller
address = os.environ["INFISICAL_DOMAIN"]
# ok: darkroom-infisical-one-caller
database = os.environ["DATABASE_URL"]
