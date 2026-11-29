"""
Tests for YouTube player client selection.

A restricted client hands back a well-formed URL — right audio-only itag, right
``ip=`` — that the CDN then refuses with 403 when FFmpeg opens it. The failure is
invisible at extraction time, so which client resolves a stream decides whether
it plays at all, and a retry has to reach a different one.
"""
import importlib

import pytest
from unittest.mock import MagicMock, patch

from cogs import sources


@pytest.fixture
def reloaded():
    """Re-imports sources so module-level env reads take effect, then restores it."""
    def load():
        return importlib.reload(sources)
    yield load
    importlib.reload(sources)


# --- Configuration ---

def test_the_preferred_clients_reach_yt_dlp(reloaded, monkeypatch):
    monkeypatch.delenv("YTDLP_PLAYER_CLIENTS", raising=False)
    module = reloaded()
    clients = module.ytdl_format_options["extractor_args"]["youtube"]["player_client"]
    assert clients == module.YOUTUBE_PLAYER_CLIENTS
    assert clients, "a preference order must be set, or yt-dlp picks tv first"


def test_the_default_order_avoids_the_restricted_tv_client(reloaded, monkeypatch):
    """
    Plain `tv` (TVHTML5) is what yt-dlp picks by default once a PO token provider
    makes it viable, and it is the one observed to 403 every stream.
    """
    monkeypatch.delenv("YTDLP_PLAYER_CLIENTS", raising=False)
    module = reloaded()
    assert "tv" not in module.YOUTUBE_PLAYER_CLIENTS


def test_the_client_order_is_overridable(reloaded, monkeypatch):
    """YouTube changes which clients it serves, so this must be fixable without a deploy."""
    monkeypatch.setenv("YTDLP_PLAYER_CLIENTS", "ios, android_vr ,mweb")
    module = reloaded()
    assert module.YOUTUBE_PLAYER_CLIENTS == ["ios", "android_vr", "mweb"]


def test_blank_entries_are_ignored(reloaded, monkeypatch):
    monkeypatch.setenv("YTDLP_PLAYER_CLIENTS", "ios,,  ,mweb,")
    module = reloaded()
    assert module.YOUTUBE_PLAYER_CLIENTS == ["ios", "mweb"]


def test_the_po_token_provider_is_not_clobbered(reloaded, monkeypatch):
    """Both extractor args live under the same key; one must not overwrite the other."""
    monkeypatch.setenv("POT_PROVIDER_URL", "http://bgutil-provider:4416")
    monkeypatch.delenv("YTDLP_PLAYER_CLIENTS", raising=False)
    module = reloaded()
    args = module.ytdl_format_options["extractor_args"]
    assert args["youtubepot-bgutilhttp"]["base_url"] == ["http://bgutil-provider:4416"]
    assert args["youtube"]["player_client"]


# --- Forced-client extraction ---

def test_forcing_clients_keeps_the_other_extractor_args(reloaded, monkeypatch):
    monkeypatch.setenv("POT_PROVIDER_URL", "http://bgutil-provider:4416")
    module = reloaded()
    with patch.object(module.yt_dlp, "YoutubeDL") as ydl:
        module.create_ytdl_for_clients(["ios"])
    options = ydl.call_args.args[0]
    assert options["extractor_args"]["youtube"]["player_client"] == ["ios"]
    # The PO token provider is still needed for the forced client to get formats.
    assert options["extractor_args"]["youtubepot-bgutilhttp"]


def test_forcing_clients_does_not_mutate_the_shared_options(reloaded, monkeypatch):
    monkeypatch.delenv("YTDLP_PLAYER_CLIENTS", raising=False)
    module = reloaded()
    before = list(module.ytdl_format_options["extractor_args"]["youtube"]["player_client"])
    with patch.object(module.yt_dlp, "YoutubeDL"):
        module.create_ytdl_for_clients(["ios"])
    assert module.ytdl_format_options["extractor_args"]["youtube"]["player_client"] == before


def test_extraction_without_forced_clients_reuses_the_shared_instance():
    """The shared instance keeps yt-dlp's warmed player cache; only retries bypass it."""
    with patch.object(sources, "_plain_ytdl", None), \
         patch.object(sources, "create_ytdl") as create, \
         patch.object(sources, "create_ytdl_for_clients") as create_forced:
        create.return_value.extract_info.return_value = {"url": "x", "entries": None}
        sources.extract_info_blocking("https://youtu.be/abc")

    create.assert_called_once()
    create_forced.assert_not_called()


def test_extraction_with_forced_clients_builds_its_own_instance():
    with patch.object(sources, "create_ytdl") as create, \
         patch.object(sources, "create_ytdl_for_clients") as create_forced:
        create_forced.return_value.extract_info.return_value = {"url": "x"}
        sources.extract_info_blocking("https://youtu.be/abc", player_clients=["ios"])

    create_forced.assert_called_once_with(["ios"])
    create.assert_not_called()
    create_forced.return_value.extract_info.assert_called_once()
