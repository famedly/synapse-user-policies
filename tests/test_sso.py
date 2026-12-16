import asyncio
import re
import sqlite3
import unittest
from unittest.mock import AsyncMock, Mock, call, patch

from synapse.media._base import ThumbnailInfo
from synapse.media.filepath import MediaFilePaths
from synapse.media.media_repository import MediaRepository
from synapse.media.storage_provider import StorageProviderWrapper
from synapse.module_api import ModuleApi
from synapse.storage.databases.main import DataStore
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

    ##= docs/requirements/user-policies.md#fm-pol-30
    ##= type=test
    ## The localpart MUST NOT consist of digits only.
    def test_localpart_of_digits_is_drawn_again(self):
        with patch("secrets.choice", side_effect="12345678" + "1234567a"):
            a = asyncio.run(self.provider.map_user_attributes(self.userinfo, {}, 0))
        self.assertEqual(a["localpart"], "1234567a")

    def test_long_name_is_cut(self):
        # Synapse refuses longer ones, and with them the sign-in.
        a = asyncio.run(
            self.provider.map_user_attributes({"sub": "1", "name": "n" * 300}, {}, 0)
        )
        self.assertEqual(a["display_name"], "n" * 256)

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


# One erased user and another one, as far as the clean-up reads them.
DATABASE = """
CREATE TABLE erased_users (user_id TEXT);
CREATE TABLE user_external_ids (auth_provider TEXT, external_id TEXT, user_id TEXT);
CREATE TABLE local_media_repository (media_id TEXT, user_id TEXT, url_cache TEXT);
INSERT INTO erased_users VALUES ('@u:x');
INSERT INTO user_external_ids VALUES
    ('oidc-google', '123', '@u:x'), ('oidc-google', '456', '@other:x');
INSERT INTO local_media_repository VALUES
    ('others', '@other:x', NULL), ('preview', '@u:x', 'https://example.org');
"""


def make_policies(
    media=("aaaaa1", "aaaaa2", "aaaaa3"), backends=(), has_media_repo=True
):
    """The database has one erased user with `media` and one external ID."""
    db = sqlite3.connect(":memory:")
    unittest.addModuleCleanup(db.close)
    db.executescript(DATABASE)
    db.executemany(
        "INSERT INTO local_media_repository VALUES (?, '@u:x', NULL)",
        [(m,) for m in media],
    )
    # Calls that Synapse does not have fail. erasure/ shows that they do what is expected.
    store = Mock(spec_set=dir(DataStore))
    store.get_local_media_thumbnails = AsyncMock(
        return_value=[ThumbnailInfo(32, 32, "crop", "image/png", 1)]
    )
    store.remove_user_external_id = AsyncMock()
    repo = Mock(spec_set=[*dir(MediaRepository), "filepaths", "media_storage"])
    repo.delete_local_media_ids = AsyncMock(return_value=([], 0))
    repo.filepaths = MediaFilePaths("/media")
    repo.media_storage.storage_providers = [
        StorageProviderWrapper(b, True, True, True) for b in backends
    ]
    api = Mock(spec_set=[*dir(ModuleApi), "_hs"])

    async def defer_to_threadpool(pool, func, **kwargs):
        return func(**kwargs)

    async def run_db_interaction(desc, func):
        return func(db.cursor())

    api.defer_to_threadpool = defer_to_threadpool
    api.run_db_interaction = run_db_interaction
    api._hs.config.media.can_load_media_repo = has_media_repo
    api._hs.get_datastores.return_value.main = store
    api._hs.get_media_repository.return_value = repo

    return UserPolicies(UserPolicies.parse_config({}), api), repo, store


def deleted(repo):
    return sorted(c.args[0][0] for c in repo.delete_local_media_ids.await_args_list)


class ErasureTest(unittest.TestCase):
    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## When an account of the homeserver is deactivated with erase, the module MUST delete all media the account uploaded.
    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## When an account of the homeserver is deactivated with erase, the module MUST remove the account's external IDs.
    def test_erased_user_loses_all_media_and_external_ids(self):
        mod, repo, store = make_policies()
        asyncio.run(mod.clean_up_erased())
        self.assertEqual(deleted(repo), ["aaaaa1", "aaaaa2", "aaaaa3"])
        store.remove_user_external_id.assert_awaited_once_with(
            "oidc-google", "123", "@u:x"
        )

    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## This MUST apply to deactivation by a server admin and by the user.
    def test_runs_after_a_deactivation(self):
        for deactivated, by_admin in ((True, True), (True, False), (False, True)):
            mod, _, _ = make_policies()
            asyncio.run(
                mod.on_user_deactivation_status_changed("@u:x", deactivated, by_admin)
            )
            self.assertEqual(
                mod._api.delayed_background_call.call_args_list,
                [call(0, mod.clean_up_erased)] if deactivated else [],
            )

    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## The module MUST repeat the deletion every hour for every erased account that still has media or external IDs.
    def test_runs_every_hour(self):
        mod, _, _ = make_policies()
        mod._api.looping_background_call.assert_called_once_with(
            mod.clean_up_erased, 60 * 60 * 1000, run_on_all_instances=True
        )

    def test_runs_only_where_the_media_repository_is(self):
        mod, _, _ = make_policies(has_media_repo=False)
        asyncio.run(mod.on_user_deactivation_status_changed("@u:x", True, True))
        mod._api.looping_background_call.assert_not_called()
        mod._api.delayed_background_call.assert_not_called()

    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## If Synapse is configured with the media storage provider synapse-s3-storage-provider, the module MUST delete these media and their thumbnails from the object storage too.
    def test_erased_user_loses_objects_and_thumbnails_in_s3(self):
        s3 = Mock(bucket="b", prefix="p/")
        mod, repo, _ = make_policies(media=("abcdef", "ghijkl"), backends=(s3,))
        asyncio.run(mod.clean_up_erased())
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
        self.assertEqual(deleted(repo), ["abcdef", "ghijkl"])

    ##= docs/requirements/user-policies.md#fm-pol-31
    ##= type=test
    ## If an object of a medium cannot be deleted from the object storage, the module MUST keep Synapse's records of this medium.
    def test_records_stay_if_s3_fails(self):
        def delete_object(Bucket, Key):
            if Key == "p/local_content/ab/cd/ef":
                raise OSError("s3 down")

        s3 = Mock(bucket="b", prefix="p/")
        s3._get_s3_client.return_value.delete_object.side_effect = delete_object
        mod, repo, _ = make_policies(media=("abcdef", "ghijkl"), backends=(s3,))
        with self.assertLogs("synapse_user_policies.user_policies", "ERROR"):
            asyncio.run(mod.clean_up_erased())
        self.assertEqual(deleted(repo), ["ghijkl"])

    def test_other_storage_provider_is_logged(self):
        mod, repo, _ = make_policies(
            media=("abcdef",), backends=(Mock(spec=["fetch"]),)
        )
        with self.assertLogs("synapse_user_policies.user_policies", "ERROR"):
            asyncio.run(mod.clean_up_erased())
        self.assertEqual(deleted(repo), ["abcdef"])

    def test_no_media(self):
        mod, repo, _ = make_policies(media=())
        asyncio.run(mod.clean_up_erased())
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

    def test_failure_does_not_stop_the_registration(self):
        mod, _, _ = make_policies()
        mod._api.get_profile_for_user = AsyncMock(side_effect=OSError("db"))
        with self.assertLogs("synapse_user_policies.user_policies", "ERROR"):
            asyncio.run(mod.on_user_registration("@0f5e-uuid:example.org"))
