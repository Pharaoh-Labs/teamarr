"""Channel management for Dispatcharr.

Handles channel CRUD operations with caching for efficient lookups
during EPG generation cycles.
"""

import logging
import threading
from typing import Any

from teamarr.dispatcharr.client import DispatcharrClient
from teamarr.dispatcharr.types import (
    DispatcharrChannel,
    DispatcharrChannelProfile,
    DispatcharrStreamProfile,
    EpgAssociationOutcome,
    OperationResult,
)

logger = logging.getLogger(__name__)


class ChannelCache:
    """In-memory cache for channels with indexed lookups.

    Provides O(1) lookups by ID, tvg_id, and channel_number.
    Thread-safe via external lock in ChannelManager.
    """

    def __init__(self):
        self._channels: list[DispatcharrChannel] | None = None
        self._by_id: dict[int, DispatcharrChannel] = {}
        self._by_tvg_id: dict[str, DispatcharrChannel] = {}
        self._by_number: dict[str, DispatcharrChannel] = {}

    def clear(self) -> None:
        """Clear all caches."""
        self._channels = None
        self._by_id.clear()
        self._by_tvg_id.clear()
        self._by_number.clear()

    def is_populated(self) -> bool:
        """Check if cache has been populated."""
        return self._channels is not None

    def populate(self, channels: list[DispatcharrChannel]) -> None:
        """Populate cache from channel list."""
        self._channels = channels
        self._by_id.clear()
        self._by_tvg_id.clear()
        self._by_number.clear()

        for ch in channels:
            self._by_id[ch.id] = ch
            if ch.tvg_id:
                self._by_tvg_id[ch.tvg_id] = ch
            if ch.channel_number:
                self._by_number[ch.channel_number] = ch

    def get_all(self) -> list[DispatcharrChannel]:
        """Get all cached channels."""
        return self._channels or []

    def get_by_id(self, channel_id: int) -> DispatcharrChannel | None:
        """O(1) lookup by ID."""
        return self._by_id.get(channel_id)

    def get_by_tvg_id(self, tvg_id: str) -> DispatcharrChannel | None:
        """O(1) lookup by tvg_id."""
        return self._by_tvg_id.get(tvg_id)

    def get_by_number(self, channel_number: str | int) -> DispatcharrChannel | None:
        """O(1) lookup by channel number."""
        return self._by_number.get(str(channel_number))

    def invalidate(self, channel_id: int) -> None:
        """Remove channel from cache after deletion."""
        channel = self._by_id.pop(channel_id, None)
        if channel:
            if channel.tvg_id and channel.tvg_id in self._by_tvg_id:
                del self._by_tvg_id[channel.tvg_id]
            if channel.channel_number and channel.channel_number in self._by_number:
                del self._by_number[channel.channel_number]
            if self._channels:
                self._channels = [c for c in self._channels if c.id != channel_id]

    def update(self, channel: DispatcharrChannel) -> None:
        """Update channel in cache (removes old version first)."""
        # Remove old version
        self.invalidate(channel.id)

        # Add new version
        self._by_id[channel.id] = channel
        if channel.tvg_id:
            self._by_tvg_id[channel.tvg_id] = channel
        if channel.channel_number:
            self._by_number[channel.channel_number] = channel
        if self._channels is not None:
            self._channels.append(channel)


class ChannelManager:
    """High-level channel operations for Dispatcharr.

    Handles channel CRUD with caching for efficient lookups.
    Thread-safe for concurrent access during EPG generation.

    Usage:
        manager = ChannelManager(client)
        manager.clear_cache()  # At start of EPG generation

        # Create channel
        result = manager.create_channel(
            name="Giants @ Cowboys",
            channel_number=5001,
            stream_ids=[456],
            tvg_id="teamarr-event-12345"
        )

        # Find by tvg_id (O(1) from cache)
        channel = manager.find_by_tvg_id("teamarr-event-12345")
    """

    # Class-level caches shared across instances (keyed by base URL)
    _caches: dict[str, ChannelCache] = {}

    def __init__(self, client: DispatcharrClient):
        """Initialize channel manager.

        Args:
            client: Authenticated DispatcharrClient instance
        """
        self._client = client
        self._url = client._base_url
        self._lock = threading.Lock()
        # None = not probed yet; False once batch-set-epg answers 404/405 (#855)
        self._batch_epg_supported: bool | None = None

        # Initialize cache for this URL if not exists
        if self._url not in self._caches:
            self._caches[self._url] = ChannelCache()

    @property
    def _cache(self) -> ChannelCache:
        """Get cache for this client's URL."""
        return self._caches[self._url]

    def clear_cache(self) -> None:
        """Clear channel cache. Call at start of each EPG generation cycle."""
        with self._lock:
            self._cache.clear()
            logger.debug("[CHANNEL_CACHE] Cleared")

    def _ensure_cache(self) -> list[DispatcharrChannel]:
        """Ensure cache is populated. Returns cached channels list.

        A failed fetch is NOT cached: caching ``[]`` would make every later
        read in the run see an empty Dispatcharr, and callers that create on
        "missing" would then duplicate every channel they own (#826). The
        next call retries instead.
        """
        populated = self._try_populate_cache()
        if populated is None:
            return []
        return populated

    def _try_populate_cache(self) -> list[DispatcharrChannel] | None:
        """Populate the cache if needed; None when the fetch failed."""
        if not self._cache.is_populated():
            raw_channels = self._client.paginated_get_or_none(
                "/api/channels/channels/?page=1&page_size=1000",
                error_context="channels",
            )
            if raw_channels is None:
                return None
            channels = [DispatcharrChannel.from_api(c) for c in raw_channels]
            self._cache.populate(channels)
            logger.debug("[CHANNEL_CACHE] Populated %d channels", len(channels))
        return self._cache.get_all()

    def fetch_channels(self) -> list[DispatcharrChannel] | None:
        """All channels, or ``None`` when Dispatcharr could not be read.

        Unlike ``get_channels`` this never answers an empty list for a failed
        read, so a caller can refuse to act rather than act on nothing.
        """
        with self._lock:
            return self._try_populate_cache()

    def refresh_channels(self) -> list[DispatcharrChannel] | None:
        """Read every channel from Dispatcharr now and replace the cache with it.

        The cache has no expiry and is otherwise replaced only by
        reconciliation at the end of a run, so between two runs it shows what
        Teamarr last saw: a stream order another tool set in the meantime is
        invisible, and a writer that edits "Dispatcharr's list" would send
        the old order back (#1321). ``None`` when the read failed on ANY page
        — the cache is then left as it was, never emptied or cut short: a
        list with channels missing reads as "those channels are gone", and
        their numbers as free.
        """
        raw_channels = self._client.paginated_get_or_none(
            "/api/channels/channels/?page=1&page_size=1000",
            error_context="channels",
            require_complete=True,
        )
        if raw_channels is None:
            return None
        channels = [DispatcharrChannel.from_api(c) for c in raw_channels]
        with self._lock:
            self._cache.populate(channels)
        logger.debug("[CHANNEL_CACHE] Refreshed %d channels", len(channels))
        return channels

    def fetch_channel_numbers(self) -> dict[int, Any] | None:
        """Every channel's number as Dispatcharr holds it now, or ``None``.

        Read from Dispatcharr each time, never from the cache: the cache is
        cleared only by reconciliation, so between two clears it shows what
        Teamarr last wrote, not what Dispatcharr holds (#1323). A read that
        fails on any page answers ``None`` — a list with channels missing
        would read as "those channels are gone".
        """
        raw_channels = self._client.paginated_get_or_none(
            "/api/channels/channels/?page=1&page_size=1000",
            error_context="channel numbers",
            require_complete=True,
        )
        if raw_channels is None:
            return None
        return {c["id"]: c.get("channel_number") for c in raw_channels if c.get("id") is not None}

    def get_channels(self, use_cache: bool = True) -> list[DispatcharrChannel]:
        """Get all channels from Dispatcharr.

        Args:
            use_cache: Whether to use/populate the cache (default: True)

        Returns:
            List of DispatcharrChannel objects
        """
        with self._lock:
            if use_cache:
                return self._ensure_cache()

            raw_channels = self._client.paginated_get(
                "/api/channels/channels/?page=1&page_size=1000",
                error_context="channels",
            )
            return [DispatcharrChannel.from_api(c) for c in raw_channels]

    def get_channel(
        self,
        channel_id: int,
        use_cache: bool = True,
    ) -> DispatcharrChannel | None:
        """Get a single channel by ID.

        Args:
            channel_id: Dispatcharr channel ID
            use_cache: Whether to use cache (default: True)

        Returns:
            DispatcharrChannel or None if not found
        """
        with self._lock:
            if use_cache:
                self._ensure_cache()
                cached = self._cache.get_by_id(channel_id)
                if cached:
                    return cached

            # Cache miss or cache disabled - fetch from API
            response = self._client.get(f"/api/channels/channels/{channel_id}/")
            if response and response.status_code == 200:
                channel = DispatcharrChannel.from_api(response.json())
                if use_cache:
                    self._cache.update(channel)
                return channel
            return None

    def get_channel_existence(
        self,
        channel_id: int,
        use_cache: bool = True,
    ) -> tuple[DispatcharrChannel | None, bool]:
        """Fetch a channel, distinguishing "confirmed gone" from "couldn't verify".

        ``get_channel`` collapses a real 404 and a transient failure (timeout,
        5xx, auth/network error) into the same ``None`` return. Callers that take
        a *destructive* action on a missing channel (soft-delete + recreate, or
        flag as orphan) must not act on a transient blip — doing so abandons the
        live Dispatcharr channel and recreates a duplicate, which in gap/strict
        numbering modes appears far away in the range (see lifecycle
        ``_handle_existing_channel`` and reconciliation orphan detection).

        Returns ``(channel, confirmed_absent)``:
          - ``(channel, False)`` — exists (cache hit or HTTP 200).
          - ``(None, True)``    — Dispatcharr returned HTTP 404; really gone.
          - ``(None, False)``   — inconclusive (no response, 5xx, network/auth
            error). Treat the channel as still present and re-verify next run.
        """
        with self._lock:
            if use_cache:
                self._ensure_cache()
                cached = self._cache.get_by_id(channel_id)
                if cached:
                    return cached, False

            response = self._client.get(f"/api/channels/channels/{channel_id}/")
            if response is not None and response.status_code == 200:
                channel = DispatcharrChannel.from_api(response.json())
                if use_cache:
                    self._cache.update(channel)
                return channel, False
            confirmed_absent = response is not None and response.status_code == 404
            return None, confirmed_absent

    def create_channel(
        self,
        name: str,
        channel_number: int | str,
        stream_ids: list[int] | None = None,
        tvg_id: str | None = None,
        channel_group_id: int | None = None,
        logo_id: int | None = None,
        channel_profile_ids: list[int] | None = None,
        stream_profile_id: int | None = None,
    ) -> OperationResult:
        """Create a new channel in Dispatcharr.

        Dispatcharr profile semantics (as of commit 6b873be):
          [] = NO profiles
          [0] = ALL profiles (sentinel value)
          [1, 2, ...] = specific profile IDs

        Args:
            name: Channel name (e.g., "Giants @ Cowboys")
            channel_number: Channel number
            stream_ids: List of stream IDs to attach (order = priority)
            tvg_id: TVG ID for XMLTV EPG matching
            channel_group_id: Optional group to assign channel to
            logo_id: Optional logo ID
            channel_profile_ids: List of profile IDs. Use [0] for all profiles,
                [] for no profiles, or specific IDs like [1, 2].
            stream_profile_id: Optional stream profile ID for transcoding/proxy

        Returns:
            OperationResult with success status and created channel data
        """
        payload: dict = {
            "name": name,
            "channel_number": str(channel_number),
            "streams": stream_ids or [],
        }

        if tvg_id:
            payload["tvg_id"] = tvg_id
        if channel_group_id:
            payload["channel_group_id"] = channel_group_id
        if logo_id:
            payload["logo_id"] = logo_id
        if channel_profile_ids is not None:
            payload["channel_profile_ids"] = channel_profile_ids
        if stream_profile_id is not None:
            payload["stream_profile_id"] = stream_profile_id

        logger.debug("[CHANNEL] Creating: %s", payload)
        response = self._client.post("/api/channels/channels/", payload)

        if response is None:
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code in (200, 201):
            channel_data = response.json()
            channel = DispatcharrChannel.from_api(channel_data)
            with self._lock:
                self._cache.update(channel)
            return OperationResult(
                success=True,
                channel=channel_data,
                data=channel_data,
            )

        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    def update_channel(
        self,
        channel_id: int,
        data: dict,
    ) -> OperationResult:
        """Update an existing channel.

        Args:
            channel_id: Dispatcharr channel ID
            data: Fields to update (name, channel_number, tvg_id, streams, etc.)

        Returns:
            OperationResult with success status and updated channel data
        """
        # Convert channel_number to string if present
        if "channel_number" in data:
            data["channel_number"] = str(data["channel_number"])

        response = self._client.patch(f"/api/channels/channels/{channel_id}/", data)

        if response is None:
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code == 200:
            channel_data = response.json()
            channel = DispatcharrChannel.from_api(channel_data)

            # DIAG: If streams were in the request, verify the API response matches
            # — membership AND order. Array order is the channel's stream priority,
            # so a Dispatcharr build that reorders what we sent is the one thing
            # that would make ordering unfixable from our side; the old
            # sorted()-only check could not have told us (#712).
            if "streams" in data:
                sent_streams = list(data["streams"])
                got_streams = list(channel.streams)
                if sorted(sent_streams) != sorted(got_streams):
                    logger.warning(
                        "[STREAM_AUDIT] API MISMATCH: ch %d sent streams=%s "
                        "but API returned streams=%s",
                        channel_id,
                        sent_streams,
                        got_streams,
                    )
                elif sent_streams != got_streams:
                    logger.warning(
                        "[STREAM_AUDIT] API REORDERED: ch %d sent streams=%s "
                        "but API returned the same streams in order %s",
                        channel_id,
                        sent_streams,
                        got_streams,
                    )

            with self._lock:
                self._cache.update(channel)
            return OperationResult(
                success=True,
                channel=channel_data,
                data=channel_data,
            )

        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    # ------------------------------------------------------------------
    # Recordings (#729)
    # ------------------------------------------------------------------

    def create_recording(
        self,
        channel_id: int,
        start_time: str,
        end_time: str,
        custom_properties: dict | None = None,
    ) -> OperationResult:
        """Schedule a DVR recording of a channel. ``data["id"]`` is the recording id.

        Dispatcharr does not de-duplicate: two identical requests make two
        recordings, so callers must remember the id they were given.
        """
        response = self._client.post(
            "/api/channels/recordings/",
            {
                "channel": channel_id,
                "start_time": start_time,
                "end_time": end_time,
                "custom_properties": custom_properties or {},
            },
        )
        if response is not None and response.status_code in (200, 201):
            return OperationResult(success=True, data=response.json())
        return OperationResult(success=False, error=self._client.parse_api_error(response))

    def update_recording(self, recording_id: int, fields: dict) -> OperationResult:
        """Change a scheduled recording (Dispatcharr reschedules its task).

        ``message == "not_found"`` when the recording no longer exists.
        """
        response = self._client.patch(f"/api/channels/recordings/{recording_id}/", fields)
        if response is not None and response.status_code == 200:
            return OperationResult(success=True, data=response.json())
        if response is not None and response.status_code == 404:
            return OperationResult(success=False, message="not_found", error="Recording not found")
        return OperationResult(success=False, error=self._client.parse_api_error(response))

    def delete_recording(self, recording_id: int) -> OperationResult:
        """Remove a recording. Already gone counts as success."""
        response = self._client.delete(f"/api/channels/recordings/{recording_id}/")
        if response is not None and response.status_code in (200, 204, 404):
            return OperationResult(success=True)
        return OperationResult(success=False, error=self._client.parse_api_error(response))

    def delete_channel(self, channel_id: int) -> OperationResult:
        """Delete a channel from Dispatcharr.

        Args:
            channel_id: Dispatcharr channel ID

        Returns:
            OperationResult with success status
        """
        logger.debug("[CHANNEL] Deleting %d", channel_id)
        response = self._client.delete(f"/api/channels/channels/{channel_id}/")

        if response is None:
            logger.warning("[CHANNEL] Delete %d: No response", channel_id)
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code in (200, 204):
            logger.debug("[CHANNEL] Delete %d: Success", channel_id)
            with self._lock:
                self._cache.invalidate(channel_id)
            return OperationResult(success=True)

        if response.status_code == 404:
            logger.debug("[CHANNEL] Delete %d: Not found", channel_id)
            with self._lock:
                self._cache.invalidate(channel_id)
            return OperationResult(success=False, error="Channel not found")

        logger.warning("[CHANNEL] Delete %d: Failed (status %d)", channel_id, response.status_code)
        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    def assign_streams(
        self,
        channel_id: int,
        stream_ids: list[int],
    ) -> OperationResult:
        """Assign streams to a channel (replaces existing streams).

        Args:
            channel_id: Dispatcharr channel ID
            stream_ids: List of stream IDs (order = priority)

        Returns:
            OperationResult with success status
        """
        return self.update_channel(channel_id, {"streams": stream_ids})

    def find_by_tvg_id(self, tvg_id: str) -> DispatcharrChannel | None:
        """Find channel by TVG ID.

        Uses O(1) lookup via cache index.

        Args:
            tvg_id: TVG ID to search for

        Returns:
            DispatcharrChannel or None if not found
        """
        with self._lock:
            self._ensure_cache()
            return self._cache.get_by_tvg_id(tvg_id)

    def find_by_number(self, channel_number: int | str) -> DispatcharrChannel | None:
        """Find channel by channel number.

        Uses O(1) lookup via cache index.

        Args:
            channel_number: Channel number to search for

        Returns:
            DispatcharrChannel or None if not found
        """
        with self._lock:
            self._ensure_cache()
            return self._cache.get_by_number(str(channel_number))

    def set_channel_epg(
        self,
        channel_id: int,
        epg_data_id: int,
    ) -> OperationResult:
        """Set EPG data source for a channel.

        Links the channel to a specific EPG data entry in Dispatcharr.

        Args:
            channel_id: Dispatcharr channel ID
            epg_data_id: EPG data ID to link

        Returns:
            OperationResult with success status
        """
        response = self._client.post(
            f"/api/channels/channels/{channel_id}/set-epg/",
            {"epg_data_id": epg_data_id},
        )

        if response is None:
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code == 200:
            return OperationResult(success=True)

        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    def batch_set_channel_epg(self, associations: list[tuple[int, int]]) -> OperationResult | None:
        """Link many channels to their EPG data in one request (#855).

        ``POST /api/channels/channels/batch-set-epg/``. Dispatcharr applies
        only the mappings that actually change and queues ONE programme parse
        per changed EPG entry; the per-channel ``set-epg`` queues a parse for
        every call, changed or not.

        Returns:
            OperationResult (``data`` carries ``channels_updated`` and
            ``programs_refreshed``), or None when this Dispatcharr build has
            no such endpoint — callers fall back to ``set_channel_epg``.
        """
        if self._batch_epg_supported is False:
            return None
        response = self._client.post(
            "/api/channels/channels/batch-set-epg/",
            {
                "associations": [
                    {"channel_id": channel_id, "epg_data_id": epg_data_id}
                    for channel_id, epg_data_id in associations
                ]
            },
        )
        if response is not None and response.status_code in (404, 405):
            self._batch_epg_supported = False
            logger.info(
                "[EPG] batch-set-epg not available on this Dispatcharr build; "
                "associating changed channels one by one"
            )
            return None
        if response is None or response.status_code != 200:
            return OperationResult(success=False, error=self._client.parse_api_error(response))
        self._batch_epg_supported = True
        try:
            data = response.json()
        except ValueError:
            data = {}
        return OperationResult(success=True, data=data if isinstance(data, dict) else {})

    def apply_epg_associations(self, associations: list[tuple[int, int]]) -> EpgAssociationOutcome:
        """Make each ``(channel_id, epg_data_id)`` mapping true, touching only what changed.

        Every run used to call ``set-epg`` on every managed channel. On the
        Dispatcharr side each call queues a full parse of the XMLTV file,
        changed or not, so the one parse a brand-new channel needed sat behind
        hundreds of redundant ones — and the media-server refresh that follows
        read a guide with no programmes for it (#855).

        Changed mappings are worked out from the channel list already cached
        for the run (an unknown channel counts as changed). With
        ``batch-set-epg`` everything is sent in one request and Dispatcharr's
        own count of updated channels is the authority; on a build without it
        only the changed channels get a ``set-epg`` call.
        """
        if not associations:
            return EpgAssociationOutcome()
        current = {ch.id: ch.epg_data_id for ch in self.get_channels()}
        changed = [(cid, eid) for cid, eid in associations if current.get(cid) != eid]

        batch = self.batch_set_channel_epg(associations)
        if batch is not None and batch.success:
            updated = (batch.data or {}).get("channels_updated")
            changed_ids = frozenset(cid for cid, _ in changed) if updated != 0 else frozenset()
            return EpgAssociationOutcome(
                applied=len(associations), changed_channel_ids=changed_ids, batched=True
            )
        if batch is not None:
            logger.warning(
                "[EPG] batch-set-epg failed (%s); associating changed channels one by one",
                batch.error,
            )

        failed: list[int] = []
        for channel_id, epg_data_id in changed:
            try:
                outcome = self.set_channel_epg(channel_id, epg_data_id)
            except Exception as e:  # noqa: BLE001 — one channel must not stop the rest
                logger.debug("[EPG] set-epg raised for channel %s: %s", channel_id, e)
                failed.append(channel_id)
                continue
            if outcome is not None and not getattr(outcome, "success", True):
                failed.append(channel_id)
        failed_set = set(failed)
        return EpgAssociationOutcome(
            applied=len(associations) - len(failed),
            failed_channel_ids=tuple(failed),
            changed_channel_ids=frozenset(cid for cid, _ in changed if cid not in failed_set),
        )

    # ========================================================================
    # Channel Profiles
    # ========================================================================

    def list_profiles(self) -> list[DispatcharrChannelProfile]:
        """List all channel profiles from Dispatcharr.

        Returns:
            List of DispatcharrChannelProfile objects
        """
        response = self._client.get("/api/channels/profiles/")

        if response is None or response.status_code != 200:
            status = response.status_code if response else "No response"
            logger.error("[CHANNEL] Failed to list profiles: %s", status)
            return []

        return [DispatcharrChannelProfile.from_api(p) for p in response.json()]

    def create_profile(self, name: str, start_empty: bool = False) -> OperationResult:
        """Create a new channel profile in Dispatcharr.

        Dispatcharr adds every existing channel to a new profile unless the
        request says ``start_empty`` (#1260). A build without the field
        ignores it and keeps the old behaviour.

        Args:
            name: Profile name
            start_empty: Create the profile with no channels in it

        Returns:
            OperationResult with success status and created profile data
        """
        if not name or not name.strip():
            return OperationResult(success=False, error="Profile name is required")

        payload: dict[str, object] = {"name": name.strip()}
        if start_empty:
            payload["start_empty"] = True
        response = self._client.post("/api/channels/profiles/", payload)

        if response is None:
            return OperationResult(success=False, error="Request failed - no response")

        if response.status_code == 201:
            return OperationResult(success=True, data=response.json())

        if response.status_code == 400:
            return OperationResult(
                success=False,
                error=response.json().get("detail", "Bad request"),
            )

        return OperationResult(
            success=False,
            error=f"Failed to create profile: {response.status_code}",
        )

    def add_to_profile(
        self,
        profile_id: int,
        channel_id: int,
    ) -> OperationResult:
        """Add channel to a channel profile.

        Uses the per-channel endpoint to enable the channel in the profile.

        Args:
            profile_id: Channel profile ID
            channel_id: Channel ID to add

        Returns:
            OperationResult with success status
        """
        response = self._client.patch(
            f"/api/channels/profiles/{profile_id}/channels/{channel_id}/",
            {"enabled": True},
        )

        if response is None:
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code == 200:
            return OperationResult(success=True)

        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    def remove_from_profile(
        self,
        profile_id: int,
        channel_id: int,
    ) -> OperationResult:
        """Remove channel from a channel profile.

        Uses the per-channel endpoint to disable the channel in the profile.

        Args:
            profile_id: Channel profile ID
            channel_id: Channel ID to remove

        Returns:
            OperationResult with success status
        """
        response = self._client.patch(
            f"/api/channels/profiles/{profile_id}/channels/{channel_id}/",
            {"enabled": False},
        )

        if response is None:
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code == 200:
            return OperationResult(success=True)

        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    def bulk_update_profile_channels(
        self,
        profile_id: int,
        add_channel_ids: list[int] | None = None,
        remove_channel_ids: list[int] | None = None,
    ) -> OperationResult:
        """Bulk update channel membership in a profile.

        More efficient than individual add_to_profile/remove_from_profile calls
        when updating multiple channels at once.

        Args:
            profile_id: Channel profile ID
            add_channel_ids: Channel IDs to enable in the profile
            remove_channel_ids: Channel IDs to disable in the profile

        Returns:
            OperationResult with success status
        """
        channels = []
        if add_channel_ids:
            channels.extend({"channel_id": cid, "enabled": True} for cid in add_channel_ids)
        if remove_channel_ids:
            channels.extend({"channel_id": cid, "enabled": False} for cid in remove_channel_ids)

        if not channels:
            return OperationResult(success=True)  # Nothing to do

        response = self._client.patch(
            f"/api/channels/profiles/{profile_id}/channels/bulk-update/",
            {"channels": channels},
        )

        if response is None:
            return OperationResult(
                success=False,
                error=self._client.parse_api_error(response),
            )

        if response.status_code == 200:
            return OperationResult(success=True)

        return OperationResult(
            success=False,
            error=self._client.parse_api_error(response),
        )

    # ========================================================================
    # Stream Profiles
    # ========================================================================

    def list_stream_profiles(self) -> list[DispatcharrStreamProfile]:
        """List all stream profiles from Dispatcharr.

        Stream profiles define how streams are processed (ffmpeg, VLC, proxy, etc).
        Only returns active profiles.

        Returns:
            List of DispatcharrStreamProfile objects
        """
        response = self._client.get("/api/core/streamprofiles/")

        if response is None or response.status_code != 200:
            status = response.status_code if response else "No response"
            logger.error("[CHANNEL] Failed to list stream profiles: %s", status)
            return []

        profiles = [DispatcharrStreamProfile.from_api(p) for p in response.json()]
        # Only return active profiles
        return [p for p in profiles if p.is_active]

    def get_epg_data_list(self, epg_source_id: int | None = None) -> list[dict]:
        """Get all EPGData entries from Dispatcharr.

        EPGData represents individual channel entries within an EPG source.
        Each entry has a tvg_id that can be used to match channels.

        Args:
            epg_source_id: Optional filter by EPG source ID

        Returns:
            List of EPGData dicts with id, tvg_id, name, icon_url, epg_source
        """
        all_epg_data = self._client.paginated_get(
            "/api/epg/epgdata/?page=1&page_size=500",
            error_context="EPG data",
        )

        if epg_source_id is not None:
            all_epg_data = [e for e in all_epg_data if e.get("epg_source") == epg_source_id]

        return all_epg_data

    def build_epg_lookup(self, epg_source_id: int | None = None) -> dict[str, dict]:
        """Build tvg_id -> EPGData lookup for batch operations.

        Args:
            epg_source_id: Optional filter by EPG source ID

        Returns:
            Dict mapping tvg_id to EPGData dict
        """
        epg_data_list = self.get_epg_data_list(epg_source_id)
        return {tvg_id: e for e in epg_data_list if (tvg_id := e.get("tvg_id"))}

    def find_epg_data_by_tvg_id(
        self,
        tvg_id: str,
        epg_source_id: int | None = None,
        epg_lookup: dict[str, dict] | None = None,
    ) -> dict | None:
        """Find EPGData by tvg_id.

        Args:
            tvg_id: The tvg_id to search for (e.g., "teamarr-event-401547679")
            epg_source_id: Optional EPG source ID to filter by
            epg_lookup: Optional pre-built lookup dict for batch operations

        Returns:
            EPGData dict if found, None otherwise
        """
        # Use pre-built lookup if provided (batch optimization)
        if epg_lookup is not None:
            return epg_lookup.get(tvg_id)

        # Otherwise fetch and search
        epg_data_list = self.get_epg_data_list(epg_source_id)
        for epg_data in epg_data_list:
            if epg_data.get("tvg_id") == tvg_id:
                return epg_data

        return None

    def get_stream_channel_map(
        self, exclude_channel_ids: set[int] | None = None
    ) -> dict[int, dict]:
        """Map each assigned stream id -> the Dispatcharr channel that carries it.

        A raw M3U stream's ``tvg_id`` lives in a different namespace from EPG
        program ``tvg_id`` values, so streams cannot be matched to programs
        directly. EPG attaches to *channels* (via ``epg_data_id``); the only
        reliable stream->EPG link is through the channel a stream is assigned
        to. This builds that reverse index in one paginated fetch so EPG
        matching can resolve a candidate stream to a channel and fetch its
        programs by ``channel_id``.

        Returns:
            Dict mapping stream id -> channel dict (id, epg_data_id, etc.).
            A stream assigned to multiple channels keeps the last one seen.
        """
        return self.get_channel_maps(exclude_channel_ids=exclude_channel_ids)[0]

    def get_channel_maps(
        self, exclude_channel_ids: set[int] | None = None
    ) -> tuple[dict[int, dict], dict[str, dict]]:
        """One paginated channel fetch -> (stream id -> channel, uuid -> channel).

        Superset of ``get_stream_channel_map`` for callers that also need the
        uuid index (loopback-stream EPG resolution: a Dispatcharr-loopback M3U
        stream's URL names its source channel by uuid) without paying for a
        second fetch. Uuid keys are lowercased.

        ``exclude_channel_ids`` keeps those channels from claiming stream->
        channel slots (#512): the map is single-slot last-write-wins, so
        Teamarr's own OUTPUT channels would otherwise steal a shared stream's
        slot from the curated channel once the attach window opens — which
        self-poisons the channel-source candidate pool and degrades curated
        EPG resolution. Excluded channels still appear in the uuid map.
        """
        channels = self._client.paginated_get(
            "/api/channels/channels/?page_size=500",
            error_context="channels",
        )
        stream_map: dict[int, dict] = {}
        uuid_map: dict[str, dict] = {}
        for ch in channels:
            if not (exclude_channel_ids and ch.get("id") in exclude_channel_ids):
                for stream_id in ch.get("streams") or []:
                    stream_map[stream_id] = ch
            uuid = ch.get("uuid")
            if uuid:
                uuid_map[str(uuid).lower()] = ch
        return stream_map, uuid_map

    def count_channels_by_group(
        self, exclude_channel_ids: set[int] | None = None
    ) -> dict[int, int]:
        """Count Dispatcharr channels per channel group (#631).

        Dispatcharr uses ONE group table for two jobs — organizing imported
        streams and organizing channels — and ``m3u_accounts`` does not
        separate them: it is written for any group name a playlist carries,
        including groups Dispatcharr auto-creates on import, and it survives
        the group being disabled or dropped by the provider. So "has channels
        in it" is the only honest test for a channel group.

        ``exclude_channel_ids`` drops Teamarr's own managed channels from the
        count, so a group holding nothing but Teamarr OUTPUT channels reads as
        empty — matching what the channel-source scan already skips.

        Returns:
            Dict mapping channel group id -> channel count (groups with zero
            channels are absent).
        """
        channels = self._client.paginated_get(
            "/api/channels/channels/?page_size=500",
            error_context="channels",
        )
        counts: dict[int, int] = {}
        for ch in channels:
            if exclude_channel_ids and ch.get("id") in exclude_channel_ids:
                continue
            group_id = ch.get("channel_group_id")
            if group_id is not None:
                counts[group_id] = counts.get(group_id, 0) + 1
        return counts
