import runpy
from pathlib import Path

import pytest

helper = runpy.run_path(str(Path(__file__).parents[1] / "scripts/uniqueos-pbx-voice-repair"))


def test_patch_only_target_section():
    patch = helper["patch_config"]
    before = (
        "[105](+)\ntransport=carrier\n\n[106](+)\ntransport=old\nfoo=bar\n\n[107](+)\nfoo=baz\n"
    )
    after = patch(before, "106", {"transport": "vpn", "media_address": "10.253.250.11"})
    assert "[105](+)\ntransport=carrier" in after
    assert "[106](+)\ntransport=vpn\nfoo=bar\nmedia_address=10.253.250.11\n" in after
    assert "[107](+)\nfoo=baz\n" in after
    assert patch(after, "106", {"transport": "vpn", "media_address": "10.253.250.11"}) == after


def test_refuse_ambiguous_override():
    with pytest.raises(ValueError, match="ambiguous"):
        helper["patch_config"]("[106]\nfoo=bar\n", "106", {"transport": "vpn"})
    with pytest.raises(ValueError, match="ambiguous"):
        helper["patch_config"]("[106](+)\n[106](+)\n", "106", {"transport": "vpn"})


def test_media_readback_preserves_blank_value():
    assert helper["settings"](" transport : \n media_address : 10.253.250.11\n") == {
        "transport": "",
        "media_address": "10.253.250.11",
    }


def test_field_verified_cli_boolean_spellings():
    assert helper["settings"](" bind_rtp_to_media_address : true\n direct_media : false\n") == {
        "bind_rtp_to_media_address": "yes",
        "direct_media": "no",
    }
