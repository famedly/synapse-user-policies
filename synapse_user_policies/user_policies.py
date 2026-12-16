import logging
from typing import Literal

from synapse.module_api import NOT_SPAM, ModuleApi
from synapse.module_api.errors import Codes, SynapseError
from synapse.types import JsonDict, RoomAlias, UserID
from synapse.util.async_helpers import concurrently_execute

from synapse_user_policies import config as cfg
from synapse_user_policies.guardrails import check_create_room, state_event_violation

logger = logging.getLogger(__name__)

CLEAN_UP_INTERVAL_MS = 60 * 60 * 1000


class UserPolicies:
    parse_config = staticmethod(cfg.parse_config)

    def __init__(self, config: cfg.Config, api: ModuleApi):
        self._config = config
        self._api = api
        ##= docs/requirements/user-policies.md#fm-pol-4
        ## The module MUST NOT restrict login, logout, changing display name and avatar, accepting an invitation, reading and sending messages, or exchanging E2EE keys.
        # Deliberately not registered: check_username_for_spam, check_registration_for_spam,
        # check_event_for_spam, user_may_join_room for invited users (returns NOT_SPAM below),
        # and every login, profile, message and key callback.
        api.register_spam_checker_callbacks(
            user_may_create_room=self.user_may_create_room,
            user_may_invite=self.user_may_invite,
            federated_user_may_invite=self.federated_user_may_invite,
            user_may_send_3pid_invite=self.user_may_send_3pid_invite,
            user_may_create_room_alias=self.user_may_create_room_alias,
            user_may_publish_room=self.user_may_publish_room,
            user_may_send_state_event=self.user_may_send_state_event,
            user_may_join_room=self.user_may_join_room,
        )
        api.register_third_party_rules_callbacks(
            check_event_allowed=self.check_event_allowed,
            on_create_room=self.on_create_room,
            on_user_deactivation_status_changed=self.on_user_deactivation_status_changed,
        )
        # Only the registration hook of the account validity callbacks; account validity itself
        # stays off.
        api.register_account_validity_callbacks(
            on_user_registration=self.on_user_registration
        )
        ##= docs/requirements/user-policies.md#fm-pol-31
        ## The module MUST repeat the deletion every hour for every erased account that still has media or external IDs.
        # With media workers, the main process may have no media repository.
        self._has_media_repo = api._hs.config.media.can_load_media_repo
        if self._has_media_repo:
            api.looping_background_call(
                self.clean_up_erased, CLEAN_UP_INTERVAL_MS, run_on_all_instances=True
            )

    ##= docs/requirements/user-policies.md#fm-pol-10
    ## The guardrails MUST apply to users of every type, including bot.
    async def on_create_room(
        self, requester, request_content: JsonDict, is_requester_admin: bool
    ) -> None:
        # No user-type or admin check on purpose: guardrails apply to everyone.
        reason = check_create_room(request_content)
        ##= docs/requirements/user-policies.md#fm-pol-11
        ## The module MUST reject a createRoom whose creator and invitations together exceed the limit, before the room exists.
        # Synapse asks about the invitations (and skips that for admins) only once the room exists.
        if not reason and not is_requester_admin:
            non_bots = len(request_content.get("invite_3pid", []))
            for user_id in {
                requester.user.to_string(),
                *request_content.get("invite", []),
            }:
                non_bots += (await self._user_type(user_id))[1] != "bot"
            if non_bots > self._config.max_default_members_per_room:
                reason = "Too many users who are not bots"
        if reason:
            raise SynapseError(403, reason, Codes.FORBIDDEN)

    async def check_event_allowed(self, event, state_events):
        encryption = state_events.get(("m.room.encryption", ""))
        if event.type == "m.room.redaction":
            ##= docs/requirements/user-policies.md#fm-pol-10
            ## The module MUST reject the redaction of a room's encryption.
            return not encryption or event.redacts != encryption.event_id, None
        if not event.is_state():
            return True, None
        if event.state_key == "" and state_event_violation(event.type, event.content):
            return False, None

        third_party = event.type == "m.room.third_party_invite"
        invitation = third_party or (
            event.type == "m.room.member"
            and event.content.get("membership") == "invite"
        )
        ##= docs/requirements/user-policies.md#fm-pol-10
        ## The module MUST reject every invitation into a room that is not encrypted.
        if invitation and (
            not encryption or state_event_violation(encryption.type, encryption.content)
        ):
            return False, None
        # Via the state endpoint, Synapse does not ask user_may_send_3pid_invite.
        if third_party:
            verdict = await self.user_may_send_3pid_invite(
                event.sender, "", "", event.room_id
            )
            return verdict is NOT_SPAM, None
        return True, None

    ##= docs/requirements/user-policies.md#fm-pol-1
    ## The module MUST determine a user's rights exclusively from the Synapse field user_type of their account.
    ##= docs/requirements/user-policies.md#fm-pol-1
    ## An account without user_type MUST count as type default.
    async def _user_type(self, user_id: str) -> tuple[bool, str | None]:
        info = await self._api.get_userinfo_by_id(user_id)
        if info is None:
            return False, None
        return True, info.user_type

    ##= docs/requirements/user-policies.md#fm-pol-2
    ## If the module cannot determine the user type of an account, it MUST reject the action.
    ##= docs/requirements/user-policies.md#fm-pol-2
    ## If the module rejects an action, Synapse MUST respond with 403 and the error code M_FORBIDDEN.
    async def _gate(self, action: str, user_id: str) -> Literal["NOT_SPAM"] | Codes:
        found, user_type = await self._user_type(user_id)
        # Codes.FORBIDDEN is M_FORBIDDEN, which Synapse answers with 403.
        if found and cfg.allowed(self._config, action, user_type):
            return NOT_SPAM
        return Codes.FORBIDDEN

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action create_room when a room is created and when a room is upgraded.
    async def user_may_create_room(self, user_id: str, room_config: JsonDict):
        return await self._gate("create_room", user_id)

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action invite on every local invitation, including invitations in the invite field of createRoom and via the state endpoint with m.room.member.
    async def user_may_invite(self, inviter: str, invitee: str, room_id: str):
        verdict = await self._gate("invite", inviter)
        if verdict is not NOT_SPAM:
            return verdict
        ##= docs/requirements/user-policies.md#fm-pol-11
        ## Multiple users of type bot MUST be allowed in a room.
        # Unknown invitee counts as non-bot (fail-closed).
        _, invitee_type = await self._user_type(invitee)
        if invitee_type != "bot" and await self._default_member_count(
            room_id, exclude=invitee
        ) >= (self._config.max_default_members_per_room):
            return Codes.FORBIDDEN
        return NOT_SPAM

    ##= docs/requirements/user-policies.md#fm-pol-11
    ## The module MUST ensure that in a room at most as many users who are not of type bot have ever been invited or been members as max_default_members_per_room specifies.
    ##= docs/requirements/user-policies.md#fm-pol-11
    ## Unless configured otherwise, max_default_members_per_room MUST equal 1.
    ##= docs/requirements/user-policies.md#fm-pol-11
    ## Every m.room.third_party_invite in the room MUST count as one user who is not of type bot, also after it has been redeemed.
    async def _default_member_count(
        self, room_id: str, exclude: str | None = None
    ) -> int:
        # Counts every non-bot member entry of any membership (left and banned too).
        # exclude: the invitee, so re-inviting an existing member does not count them twice.
        state = await self._api.get_room_state(
            room_id, [("m.room.member", None), ("m.room.third_party_invite", None)]
        )
        count = 0
        for event_type, state_key in state:
            if event_type == "m.room.third_party_invite":
                # The invitee is unknown until redeemed: count as non-bot (fail-closed).
                count += 1
                continue
            if state_key == exclude:
                continue
            _, user_type = await self._user_type(state_key)
            count += user_type != "bot"  # unknown userinfo also yields None
        return count

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action invite_3pid on invitations by email address or phone number, including m.room.third_party_invite via the state endpoint.
    ##= docs/requirements/user-policies.md#fm-pol-11
    ## The limit MUST also apply to invitations by email address or phone number, whose invitee counts as a user who is not of type bot.
    async def user_may_send_3pid_invite(
        self, inviter: str, medium: str, address: str, room_id: str
    ):
        verdict = await self._gate("invite_3pid", inviter)
        # Synapse does not call user_may_invite when the invitation is redeemed, so the cap is checked here.
        if verdict is NOT_SPAM and await self._default_member_count(room_id) >= (
            self._config.max_default_members_per_room
        ):
            return Codes.FORBIDDEN
        return verdict

    ##= docs/requirements/user-policies.md#fm-pol-7
    ## The module MUST reject every invitation from another homeserver.
    async def federated_user_may_invite(self, event):
        return Codes.FORBIDDEN

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action create_room_alias when an alias is created, including via room_alias_name in createRoom.
    async def user_may_create_room_alias(self, user_id: str, room_alias: RoomAlias):
        return await self._gate("create_room_alias", user_id)

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action publish_room when a room is published in the room directory.
    async def user_may_publish_room(self, user_id: str, room_id: str):
        return await self._gate("publish_room", user_id)

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action send_state_event on every PUT to a room's state endpoint.
    async def user_may_send_state_event(
        self,
        user_id: str,
        room_id: str,
        event_type: str,
        state_key: str,
        content: JsonDict,
    ):
        return await self._gate("send_state_event", user_id)

    ##= docs/requirements/user-policies.md#fm-pol-3
    ## The module MUST check the action join_uninvited_room on every join to a room the user has not been invited to.
    async def user_may_join_room(self, user_id: str, room_id: str, is_invited: bool):
        if is_invited:
            return NOT_SPAM
        return await self._gate("join_uninvited_room", user_id)

    ##= docs/requirements/user-policies.md#fm-pol-31
    ## This MUST apply to deactivation by a server admin and by the user.
    async def on_user_deactivation_status_changed(
        self, user_id: str, deactivated: bool, by_admin: bool
    ) -> None:
        # In the background: many media take longer than callers wait. Synapse marks the user
        # erased before it calls this.
        if deactivated and self._has_media_repo:
            self._api.delayed_background_call(0, self.clean_up_erased)

    ##= docs/requirements/user-policies.md#fm-pol-31
    ## When an account of the homeserver is deactivated with erase, the module MUST delete all media the account uploaded.
    ##= docs/requirements/user-policies.md#fm-pol-31
    ## When an account of the homeserver is deactivated with erase, the module MUST remove the account's external IDs.
    async def clean_up_erased(self) -> None:
        """Deletes what erased users left. Safe to run twice at the same time."""

        # The module API has neither media nor external ID calls: this uses Synapse's store and
        # media repository, as its admin API does (DELETE /_synapse/admin/v1/users/<id>/media,
        # PUT /_synapse/admin/v2/users/<id> with external_ids).
        def leftovers(txn):
            txn.execute(
                "SELECT auth_provider, external_id, user_id"
                " FROM user_external_ids JOIN erased_users USING (user_id)"
            )
            external_ids = txn.fetchall()
            # Synapse stores the files of URL previews elsewhere and expires them itself.
            txn.execute(
                "SELECT media_id FROM local_media_repository"
                " JOIN erased_users USING (user_id) WHERE url_cache IS NULL"
            )
            return external_ids, [media_id for (media_id,) in txn.fetchall()]

        external_ids, media_ids = await self._api.run_db_interaction(
            "user_policies_erased_leftovers", leftovers
        )
        store = self._api._hs.get_datastores().main
        for external_id in external_ids:
            await store.remove_user_external_id(*external_id)
        if not media_ids:
            return

        repo = self._api._hs.get_media_repository()
        # Synapse's StorageProvider interface can only store and fetch.
        backends = []
        for provider in repo.media_storage.storage_providers:
            if hasattr(provider.backend, "_get_s3_client"):
                backends.append(provider.backend)
            else:
                logger.error("Cannot delete media from storage provider %s", provider)

        ##= docs/requirements/user-policies.md#fm-pol-31
        ## If Synapse is configured with the media storage provider synapse-s3-storage-provider, the module MUST delete these media and their thumbnails from the object storage too.
        ##= docs/requirements/user-policies.md#fm-pol-31
        ## If an object of a medium cannot be deleted from the object storage, the module MUST keep Synapse's records of this medium.
        async def delete(media_id: str) -> None:
            try:
                paths = [repo.filepaths.local_media_filepath_rel(media_id)] + [
                    repo.filepaths.local_media_thumbnail_rel(
                        media_id, t.width, t.height, t.type, t.method
                    )
                    for t in await store.get_local_media_thumbnails(media_id)
                ]
                for s3 in backends:
                    for path in paths:
                        await self._api.defer_to_threadpool(
                            s3._s3_pool,
                            s3._get_s3_client().delete_object,
                            Bucket=s3.bucket,
                            Key=s3.prefix + path,
                        )
                await repo.delete_local_media_ids([media_id])
            except Exception:
                logger.exception("Deleting the erased media %s failed", media_id)

        await concurrently_execute(delete, media_ids, 10)

    ##= docs/requirements/user-policies.md#fm-pol-30
    ## When an account is created whose display name equals its localpart, the module MUST remove the display name.
    async def on_user_registration(self, user_id: str) -> None:
        # Synapse falls back to the localpart when the identity provider gives no name (Apple);
        # without it, clients and the operator see that no name is set. Public module API only:
        # Synapse's profile handler stores an empty display name as none.
        user = UserID.from_string(user_id)
        try:
            profile = await self._api.get_profile_for_user(user.localpart)
            if profile.display_name == user.localpart:
                await self._api.set_displayname(user, "")
        except Exception:
            # The account exists already: failing here would fail the sign-in and leave it unlinked.
            logger.exception("Removing the display name of %s failed", user_id)
