import asyncio
import re
import unittest
from unittest.mock import AsyncMock, Mock

from synapse.media._base import ThumbnailInfo
from synapse.media.filepath import MediaFilePaths
from synapse.media.storage_provider import StorageProviderWrapper
from synapse.types import UserID

from synapse_user_policies import RandomLocalpartMapping, UserPolicies

LOCALPART = re.compile(r"^[0-9abcdefghjkmnpqrstvwxyz]{8}$")


class RandomLocalpartMappingTest(unittest.TestCase):
    def setUp(self):
        self.provider = RandomLocalpartMapping(
            RandomLocalpartMapping.parse_config({}), Mock()
        )
        self.userinfo = {
            "sub": "123",
            "email": "a@example.org",
            "email_verified": True,
            "name": "Ann",
            "picture": "https://x/p",
        }

    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## For a new account, the mapping provider MUST return a localpart of 8 characters, each chosen at random with a cryptographically secure generator from the alphabet 0123456789abcdefghjkmnpqrstvwxyz.
    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## The mapping provider MUST NOT let the user confirm or choose the localpart.
    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## For a new account, the mapping provider MUST take over the claim name of the identity provider as the display name, if it is present.
    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## The mapping provider MUST NOT take over an avatar or email addresses from the identity provider.
    def test_random_localpart_and_name_only(self):
        a = asyncio.run(self.provider.map_user_attributes(self.userinfo, {}, 0))
        b = asyncio.run(self.provider.map_user_attributes(self.userinfo, {}, 1))
        self.assertRegex(a["localpart"], LOCALPART)
        self.assertRegex(b["localpart"], LOCALPART)
        self.assertNotEqual(a["localpart"], b["localpart"])
        self.assertEqual(
            {k: v for k, v in a.items() if k != "localpart"},
            {
                "confirm_localpart": False,
                "display_name": "Ann",
                "picture": None,
                "emails": [],
            },
        )

    def test_no_name_claim(self):
        # Apple's id_token has no name.
        a = asyncio.run(self.provider.map_user_attributes({"sub": "123"}, {}, 0))
        self.assertIsNone(a["display_name"])
        a = asyncio.run(
            self.provider.map_user_attributes({"sub": "1", "name": "  "}, {}, 0)
        )
        self.assertIsNone(a["display_name"])

    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## The mapping provider MUST use the claim sub of the identity provider as the remote user ID.
    def test_remote_user_id_is_sub(self):
        self.assertEqual(self.provider.get_remote_user_id(self.userinfo), "123")

    def test_no_config(self):
        with self.assertRaises(ValueError):
            RandomLocalpartMapping.parse_config(
                {"localpart_template": "{{ user.email }}"}
            )


def make_policies(erased=True, media=("m1", "m2", "m3"), backends=()):
    store = Mock()
    store.is_user_erased = AsyncMock(return_value=erased)

    async def paginate(start, limit, user_id):
        return [Mock(media_id=m) for m in media[start : start + 2]], len(media)

    store.get_local_media_by_user_paginate = AsyncMock(side_effect=paginate)
    store.get_local_media_thumbnails = AsyncMock(
        return_value=[ThumbnailInfo(32, 32, "crop", "image/png", 1)]
    )
    store.get_external_ids_by_user = AsyncMock(return_value=[("oidc-google", "123")])
    store.remove_user_external_id = AsyncMock()
    repo = Mock()
    repo.delete_local_media_ids = AsyncMock(return_value=([], 0))
    repo.filepaths = MediaFilePaths("/media")
    repo.media_storage.storage_providers = [
        StorageProviderWrapper(b, True, True, True) for b in backends
    ]
    api = Mock()

    async def defer_to_threadpool(pool, func, **kwargs):
        return func(**kwargs)

    api.defer_to_threadpool = defer_to_threadpool
    api._hs.get_datastores.return_value.main = store
    api._hs.get_media_repository.return_value = repo

    return UserPolicies(UserPolicies.parse_config({}), api), repo, store


class MediaPurgeTest(unittest.TestCase):
    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## When an account of the homeserver is deactivated with erase, the module MUST delete all media the account uploaded.
    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## When an account of the homeserver is deactivated with erase, the module MUST remove the account's external IDs.
    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## This MUST apply to deactivation by a server admin and by the user.
    def test_erased_user_loses_all_media_and_external_ids(self):
        for by_admin in (True, False):
            mod, repo, store = make_policies()
            asyncio.run(mod.on_user_deactivation_status_changed("@u:x", True, by_admin))
            repo.delete_local_media_ids.assert_awaited_once_with(["m1", "m2", "m3"])
            store.remove_user_external_id.assert_awaited_once_with(
                "oidc-google", "123", "@u:x"
            )

    def test_keeps_media_without_erase_or_on_reactivation(self):
        for erased, deactivated in ((False, True), (True, False)):
            mod, repo, store = make_policies(erased=erased)
            asyncio.run(
                mod.on_user_deactivation_status_changed("@u:x", deactivated, True)
            )
            repo.delete_local_media_ids.assert_not_awaited()
            store.remove_user_external_id.assert_not_awaited()

    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## If Synapse is configured with the media storage provider synapse-s3-storage-provider, the module MUST delete these media and their thumbnails from the object storage too.
    def test_erased_user_loses_objects_and_thumbnails_in_s3(self):
        s3 = Mock(bucket="b", prefix="p/")
        mod, repo, _ = make_policies(media=("abcdef", "ghijkl"), backends=(s3,))
        asyncio.run(mod.on_user_deactivation_status_changed("@u:x", True, True))
        delete = s3._get_s3_client.return_value.delete_object
        self.assertCountEqual(
            [c.kwargs for c in delete.call_args_list],
            [
                {"Bucket": "b", "Key": f"p/{key}"}
                for key in (
                    "local_content/ab/cd/ef",
                    "local_thumbnails/ab/cd/ef/32-32-image-png-crop",
                    "local_content/gh/ij/kl",
                    "local_thumbnails/gh/ij/kl/32-32-image-png-crop",
                )
            ],
        )
        repo.delete_local_media_ids.assert_awaited_once_with(["abcdef", "ghijkl"])

    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## If an object cannot be deleted from the object storage, the module MUST keep Synapse's records of the account's media.
    def test_records_stay_if_s3_fails(self):
        s3 = Mock(bucket="b", prefix="p/")
        s3._get_s3_client.return_value.delete_object.side_effect = OSError("s3 down")
        mod, repo, _ = make_policies(media=("abcdef",), backends=(s3,))
        with self.assertRaises(OSError):
            asyncio.run(mod.on_user_deactivation_status_changed("@u:x", True, True))
        repo.delete_local_media_ids.assert_not_awaited()

    def test_other_storage_provider_is_logged(self):
        mod, repo, _ = make_policies(
            media=("abcdef",), backends=(Mock(spec=["fetch"]),)
        )
        with self.assertLogs("synapse_user_policies.user_policies", "ERROR"):
            asyncio.run(mod.on_user_deactivation_status_changed("@u:x", True, True))
        repo.delete_local_media_ids.assert_awaited_once_with(["abcdef"])

    def test_no_media(self):
        mod, repo, _ = make_policies(media=())
        asyncio.run(mod.on_user_deactivation_status_changed("@u:x", True, False))
        repo.delete_local_media_ids.assert_not_awaited()


class NoLocalpartDisplayNameTest(unittest.TestCase):
    def run_registration(self, user_id, displayname):
        mod, _, _ = make_policies()
        api = mod._api
        api.get_profile_for_user = AsyncMock(
            return_value=Mock(display_name=displayname)
        )
        api.set_displayname = AsyncMock()
        asyncio.run(mod.on_user_registration(user_id))
        return api

    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## When an account is created whose display name equals its localpart, the module MUST remove the display name.
    def test_localpart_as_display_name_is_removed(self):
        uid = "@0f5e-uuid:example.org"
        api = self.run_registration(uid, "0f5e-uuid")
        api.get_profile_for_user.assert_awaited_once_with("0f5e-uuid")
        # Synapse's profile handler stores an empty display name as none.
        api.set_displayname.assert_awaited_once_with(UserID.from_string(uid), "")

    def test_real_name_stays(self):
        for name in ("Ann", None, ""):
            api = self.run_registration("@0f5e-uuid:example.org", name)
            api.set_displayname.assert_not_awaited()
