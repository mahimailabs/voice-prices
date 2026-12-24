"""Fish Audio direct (own API key) pricing, as reported by the LiveKit fishaudio plugin."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

import pytest

from voice_prices import Usage, calc_price


@pytest.mark.parametrize(
    ('model', 'expected'),
    [
        ('s3-pro', '0.015'),
        ('s2-pro', '0.015'),
        ('s2.1-pro', '0.015'),
        ('s1', '0.015'),
        ('drama-3', '0.05'),
        ('s3-pro-free', '0'),
    ],
)
def test_tts_rates_per_thousand_bytes(model: str, expected: str):
    result = calc_price(Usage(characters=1000), model_ref=model, provider_id='fishaudio')
    assert result.total_price == Decimal(expected)
    assert result.provider.id == 'fishaudio'


def test_plugin_provider_name_resolves_to_fish_audio():
    # The LiveKit plugin reports provider "FishAudio"; a bare `s2-pro` must not fall to LiveKit.
    result = calc_price(Usage(characters=1_000_000), model_ref='s2-pro', provider_api_url='https://api.fish.audio')
    assert result.provider.id == 'fishaudio'
    assert result.total_price == Decimal('15')


@pytest.mark.parametrize(
    ('model', 'moment', 'expected'),
    [
        ('transcribe-stream-2', '2026-12-24T12:00:00+00:00', '0.033333'),
        ('transcribe-stream-2', '2027-01-01T08:00:00+00:00', '0.072222'),
        ('transcribe-2-pro', '2026-12-24T12:00:00+00:00', '0.016667'),
        ('transcribe-2-pro', '2027-01-01T08:00:00+00:00', '0.044444'),
        ('transcribe-1', '2026-12-24T12:00:00+00:00', '0.1'),
        ('transcribe-1', '2027-01-01T08:00:00+00:00', '0.044444'),
        ('transcribe-1-pro', '2027-01-01T08:00:00+00:00', '0.1'),
        ('transcribe-stream-1', '2027-01-01T08:00:00+00:00', '0.1'),
    ],
)
def test_stt_launch_prices_end_on_january_first(model: str, moment: str, expected: str):
    result = calc_price(
        Usage(audio_input_seconds=Decimal(1000)),
        model_ref=model,
        provider_id='fishaudio',
        genai_request_timestamp=datetime.fromisoformat(moment),
    )
    assert result.total_price == Decimal(expected)
