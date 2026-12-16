"""Accounts created by Synapse's own SSO (`oidc_providers`): random localparts, and the name of
the identity provider at the first sign-in, nothing else."""

import secrets
from typing import Any

# Crockford Base32 in lower case: no i, l, o or u, so a localpart read out or typed is not misread.
LOCALPART_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
LOCALPART_LENGTH = 8


##= docs/requirements/user-policies.md#fm-pol-30
## The module MUST provide the OIDC user mapping provider synapse_user_policies.RandomLocalpartMapping.
class RandomLocalpartMapping:
    def __init__(self, config: Any, module_api: Any = None):
        # Synapse passes the ModuleApi only to providers that accept it; neither is needed.
        pass

    @staticmethod
    def parse_config(config: dict) -> None:
        if config:
            raise ValueError("RandomLocalpartMapping takes no configuration")

    ##= docs/requirements/user-policies.md#fm-pol-30
    ## The mapping provider MUST use the claim sub of the identity provider as the remote user ID.
    def get_remote_user_id(self, userinfo: Any) -> str:
        return str(userinfo["sub"])

    async def map_user_attributes(
        self, userinfo: Any, token: Any, failures: int
    ) -> dict:
        ##= docs/requirements/user-policies.md#fm-pol-30
        ## The localpart MUST NOT consist of digits only.
        # A taken localpart makes Synapse call again (failures + 1); every call draws anew.
        localpart = ""
        while not localpart or localpart.isdigit():
            localpart = "".join(
                secrets.choice(LOCALPART_ALPHABET) for _ in range(LOCALPART_LENGTH)
            )
        # Only called for a new account: Synapse finds known users by (idp_id, sub).
        ##= docs/requirements/user-policies.md#fm-pol-30
        ## For a new account, the mapping provider MUST return a localpart of 8 characters, each chosen at random with a cryptographically secure generator from the alphabet 0123456789abcdefghjkmnpqrstvwxyz.
        ##= docs/requirements/user-policies.md#fm-pol-30
        ## The mapping provider MUST NOT let the user confirm or choose the localpart.
        ##= docs/requirements/user-policies.md#fm-pol-30
        ## For a new account, the mapping provider MUST take over the claim name of the identity provider as the display name, if it is present.
        # Synapse refuses a display name of more than 256 characters, and with it the sign-in.
        name = str(userinfo.get("name") or "").strip()[:256] or None
        ##= docs/requirements/user-policies.md#fm-pol-30
        ## The mapping provider MUST NOT take over an avatar or email addresses from the identity provider.
        return {
            "localpart": localpart,
            "confirm_localpart": False,
            "display_name": name,
            "picture": None,
            "emails": [],
        }

    async def get_extra_attributes(self, userinfo: Any, token: Any) -> dict:
        return {}
