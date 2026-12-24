"""Generate the `livekit` and `livekit-scale` provider YAMLs from LiveKit's pricing JSON.

LiveKit Inference is a gateway (like OpenRouter): it resells STT, TTS, and LLM models
under a single API key at its own per-model rates, distinct from buying direct. LiveKit
publishes Build and Ship tiers identically for every model, and only Scale ever differs
(and only for STT/TTS, never LLM). So we emit two providers:

- ``livekit``: every active model at the Build/Ship price.
- ``livekit-scale``: only the models whose Scale price differs, with
  ``fallback_model_providers: [livekit]`` so LLM and flat-priced voice models reuse the
  ``livekit`` price instead of being duplicated.

Source: structured pricing data embedded in LiveKit's pricing page, normalized to JSON (``.inference.{stt,tts,llm}``). Numbers are
exact decimal strings; conversions to our fields are deterministic:

- STT ``$/min`` -> ``input_audio_kseconds`` (``* 1000 / 60``)
- TTS ``$/1,000,000 chars`` -> ``input_kchars`` (``/ 1000``)
- LLM ``$/1,000,000 tokens`` -> ``input_mtok`` / ``output_mtok`` / ``cache_read_mtok`` (1:1)

This module is build-side only (not shipped in the ``voice_prices`` wheel). Regenerate
with ``make livekit-get`` after refreshing the source JSON.
"""

from __future__ import annotations

import json
import os
import textwrap
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, cast

from .utils import package_dir, root_dir

PRICING_URL = 'https://livekit.com/pricing/inference'
API_PATTERN = r'https://[^/]*\.livekit\.cloud'
_DEFAULT_JSON = package_dir / 'sources' / 'livekit_pricing.json'
_SIX_DP = Decimal('0.000001')

LLM_METRIC_FIELD = {
    'input_tokens': 'input_mtok',
    'output_tokens': 'output_mtok',
    'cached_input_tokens': 'cache_read_mtok',
    'cache_write_tokens': 'cache_write_mtok',
}

# Metrics LiveKit publishes that this catalog has no field for. They are left out of the price
# block (never folded into another rate) and named in the model's price_comments instead.
UNMODELLED_LLM_METRICS = {
    'cache_write_extended_tokens': 'extended-retention cache writes',
}

# Render order for the priced fields; only the ones a model actually sets are emitted.
_PRICE_FIELD_ORDER = (
    'input_mtok',
    'output_mtok',
    'cache_read_mtok',
    'cache_write_mtok',
    'input_kchars',
    'input_audio_kseconds',
)

_BASE_COMMENT = (
    'LiveKit Inference is a gateway that resells STT, TTS, and LLM models under a single API key, '
    'at its own per-model rates (distinct from buying direct from each vendor). These are the '
    'Build/Ship tier prices, which LiveKit publishes identically for both plans; Scale-tier '
    'discounts live in the livekit-scale provider. Resolution is by explicit provider_id '
    '(VoiceGateway passes provider_id=livekit); model_match is intentionally omitted so a bare '
    'model ref still resolves to the direct vendor. Conversions: STT $/min to input_audio_kseconds '
    '(x1000/60); TTS $/1M chars to input_kchars (/1000); LLM $/1M tokens map 1:1. Realtime bundled '
    'models and LiveKit Cloud platform per-minute rates are out of scope. Source: LiveKit '
    'pricing page structured data; regenerate with make livekit-get.'
)
_SCALE_COMMENT = (
    'Scale-tier prices for LiveKit Inference. Only models whose Scale rate differs from Build/Ship '
    'are listed here; LLM models (identical across all tiers) and flat-priced voice models fall '
    'back to the livekit provider via fallback_model_providers. Same conversions and source as the '
    'livekit provider.'
)


def stt_rate(per_min: str | Decimal) -> Decimal:
    """Convert a LiveKit STT rate in ``$/min`` to our ``input_audio_kseconds`` ($ per 1000 sec)."""
    return (Decimal(per_min) * 1000 / 60).quantize(_SIX_DP, rounding=ROUND_HALF_UP)


def tts_rate(per_mchar: str | Decimal) -> Decimal:
    """Convert a LiveKit TTS rate in ``$/1,000,000 chars`` to our ``input_kchars`` ($ per 1000 chars)."""
    return Decimal(per_mchar) / 1000


def scale_differs(entry: dict[str, Any]) -> bool:
    """Whether any of a model's rates is cheaper on Scale than on Build/Ship."""
    rates = cast('list[dict[str, Any]]', entry['rates'])
    if entry.get('promotion'):
        rates = [*rates, *entry['promotion']['regular_rates']]
    for window in cast('list[dict[str, Any]]', entry.get('past_promotions', [])):
        rates = [*rates, *window['rates']]
    return any(Decimal(str(r['build'])) != Decimal(str(r['scale'])) for r in rates)


def _timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace('Z', '+00:00'))


def _model_prices(entry: dict[str, Any], modality: str, tier: str) -> dict[str, Decimal]:
    rates = cast('list[dict[str, Any]]', entry['rates'])
    model_id = entry.get('model_id')
    # We emit a single Build/Ship tier; fail loudly if LiveKit ever prices them apart so the
    # divergence is handled rather than silently dropped.
    for rate in rates:
        if Decimal(str(rate['build'])) != Decimal(str(rate['ship'])):
            raise ValueError(
                f'LiveKit model {model_id!r} prices Ship differently from Build '
                f'(metric {rate.get("metric")!r}); the generator emits one Build/Ship tier and '
                f'assumes they are equal. Resolve the divergence before regenerating.'
            )
    if modality == 'stt':
        return {'input_audio_kseconds': stt_rate(str(rates[0][tier]))}
    if modality == 'tts':
        return {'input_kchars': tts_rate(str(rates[0][tier]))}
    prices: dict[str, Decimal] = {}
    for rate in rates:
        metric = str(rate['metric'])
        if metric in UNMODELLED_LLM_METRICS:
            continue
        field = LLM_METRIC_FIELD.get(metric)
        if field is None:
            raise ValueError(
                f'Unknown LiveKit LLM rate metric {metric!r} for model {model_id!r}; '
                f'add it to LLM_METRIC_FIELD in livekit_gen.py.'
            )
        prices[field] = Decimal(str(rate[tier]))
    return prices


def _build_models(
    inference: dict[str, Any], tier: str, *, only_scale_differs: bool, checked_date: date
) -> list[dict[str, Any]]:
    models: list[dict[str, Any]] = []
    for modality in ('stt', 'tts', 'llm', 'decision'):
        for entry in cast('list[dict[str, Any]]', inference.get(modality, [])):
            # The pricing feed also flags models that are still callable until a future
            # retirement. Annotate retirement_date from LiveKit's model availability docs.
            retirement_date = entry.get('retirement_date')
            if entry.get('is_deprecated') and (
                retirement_date is None or date.fromisoformat(retirement_date) <= checked_date
            ):
                continue
            if only_scale_differs and not scale_differs(entry):
                continue
            prices = _model_prices(entry, modality, tier)
            models.append(
                {
                    'id': entry['model_id'],
                    'name': entry['model_label'],
                    'match': (
                        {'or': [{'equals': ref} for ref in [entry['model_id'], *entry['aliases']]]}
                        if entry.get('aliases')
                        else {'equals': entry['model_id']}
                    ),
                    # Opt out of the collapse-models pipeline step: LiveKit has many same-price
                    # variants (nova-2 family, sonic-3 family, gpt-5.x) whose ids start with a
                    # shorter model's id, which collapse would merge into one or-matched row. Keeping
                    # them distinct preserves per-model comparison rows and makes generation
                    # idempotent (generator output == committed form, no separate collapse step).
                    'collapse': False,
                    'prices_checked': checked_date,
                    'pricing_source_url': PRICING_URL,
                    'provenance': {'api_backed': True},
                    'prices': prices,
                }
            )
            if entry.get('price_comments'):
                models[-1]['price_comments'] = entry['price_comments']
            unmodelled = [
                f'{UNMODELLED_LLM_METRICS[str(r["metric"])]} (${r[tier]}/1M tokens)'
                for r in cast('list[dict[str, Any]]', entry['rates'])
                if str(r['metric']) in UNMODELLED_LLM_METRICS
            ]
            if unmodelled:
                models[-1]['price_comments'] = (
                    models[-1].get('price_comments', '') + ' Not priced here: ' + ', '.join(unmodelled) + '.'
                ).strip()
            promotion = entry.get('promotion')
            # Each promotion window, past or live, prices usage inside it at its promotional rate;
            # outside every window the regular rate applies.
            windows = [
                (
                    window['starts_at'],
                    window['ends_at'],
                    _model_prices({**entry, 'rates': window['rates']}, modality, tier),
                )
                for window in cast('list[dict[str, Any]]', entry.get('past_promotions', []))
            ]
            if promotion:
                windows.append((promotion['starts_at'], promotion['ends_at'], prices))
            if windows:
                regular = (
                    _model_prices({**entry, 'rates': promotion['regular_rates']}, modality, tier)
                    if promotion
                    else prices
                )
                schedule: list[dict[str, Any]] = [{'prices': regular}]
                for starts_at, ends_at, promo_prices in sorted(windows, key=lambda w: w[0]):
                    schedule.append({'constraint': {'start_timestamp': _timestamp(starts_at)}, 'prices': promo_prices})
                    schedule.append({'constraint': {'start_timestamp': _timestamp(ends_at)}, 'prices': regular})
                models[-1]['prices'] = schedule
            elif prices and all(rate == 0 for rate in prices.values()):
                models[-1]['free'] = True
            if entry.get('is_deprecated'):
                models[-1]['deprecated'] = True
                models[-1]['price_comments'] = (
                    (models[-1]['price_comments'] + ' ' if models[-1].get('price_comments') else '')
                    + f'LiveKit schedules retirement for {retirement_date}. '
                    'Source: https://docs.livekit.io/agents/models/inference/#models'
                )
    models.sort(key=lambda m: cast('str', m['id']))
    return models


def build_provider(inference: dict[str, Any], *, scale: bool, checked_date: date) -> dict[str, Any]:
    """Build a provider dict (validatable by ``Provider``) for one tier of LiveKit Inference."""
    tier = 'scale' if scale else 'build'
    provider: dict[str, Any] = {
        'name': 'LiveKit Inference (Scale)' if scale else 'LiveKit Inference',
        'id': 'livekit-scale' if scale else 'livekit',
        'pricing_urls': ['https://livekit.io/pricing', PRICING_URL],
        'api_pattern': API_PATTERN,
        'pricing_tier': 'Scale' if scale else 'Build/Ship',
    }
    if scale:
        provider['fallback_model_providers'] = ['livekit']
        provider['price_comments'] = _SCALE_COMMENT
    else:
        provider['provider_match'] = {'contains': 'livekit'}
        provider['price_comments'] = _BASE_COMMENT
    provider['models'] = _build_models(inference, tier, only_scale_differs=scale, checked_date=checked_date)
    return provider


def _fmt(value: Decimal) -> str:
    """Format a Decimal as a plain (non-exponent) number with trailing zeros stripped."""
    text = format(value, 'f')
    if '.' in text:
        text = text.rstrip('0').rstrip('.')
    return text


def render_yaml(provider: dict[str, Any]) -> str:
    """Render a provider dict to a provider YAML string matching the catalog's house style."""
    lines: list[str] = ['# yaml-language-server: $schema=.schema.json']
    lines.append(f'name: {provider["name"]}')
    lines.append(f'id: {provider["id"]}')
    lines.append(f'pricing_tier: {provider["pricing_tier"]}')
    lines.append('pricing_urls:')
    for url in cast('list[str]', provider['pricing_urls']):
        lines.append(f'  - {url}')
    lines.append(f"api_pattern: '{provider['api_pattern']}'")
    if 'provider_match' in provider:
        match = cast('dict[str, str]', provider['provider_match'])
        lines.append('provider_match:')
        lines.append(f'  contains: {match["contains"]}')
    if 'fallback_model_providers' in provider:
        lines.append('fallback_model_providers:')
        for fallback in cast('list[str]', provider['fallback_model_providers']):
            lines.append(f'  - {fallback}')
    lines.append('price_comments: >-')
    lines.extend(f'  {line}' for line in textwrap.wrap(cast('str', provider['price_comments']), width=95))
    lines.append('models:')
    for model in cast('list[dict[str, Any]]', provider['models']):
        model_id = cast('str', model['id'])
        lines.append(f'  - id: {model_id}')
        lines.append(f'    name: {model["name"]}')
        lines.append('    match:')
        match = model['match']
        if 'or' in match:
            lines.append('      or:')
            lines.extend(f'        - equals: {clause["equals"]}' for clause in match['or'])
        else:
            lines.append(f'      equals: {model_id}')
        lines.append('    collapse: false')
        lines.append(f'    prices_checked: {cast("date", model["prices_checked"]).isoformat()}')
        lines.append(f'    pricing_source_url: {model["pricing_source_url"]}')
        lines.extend(['    provenance:', '      api_backed: true'])
        if model.get('deprecated'):
            lines.append('    deprecated: true')
        if model.get('free'):
            lines.append('    free: true')
        if model.get('price_comments'):
            lines.append('    price_comments: >-')
            lines.extend(f'      {line}' for line in textwrap.wrap(model['price_comments'], width=93))
        prices = model['prices']
        if isinstance(prices, list):
            lines.append('    prices:')
            for block in cast('list[dict[str, Any]]', prices):
                if block.get('constraint'):
                    lines.append('      - constraint:')
                    lines.append(f"          start_timestamp: '{block['constraint']['start_timestamp'].isoformat()}'")
                    lines.append('        prices:')
                else:
                    lines.append('      - prices:')
                for field in _PRICE_FIELD_ORDER:
                    if field in block['prices']:
                        lines.append(f'          {field}: {_fmt(block["prices"][field])}')
        else:
            lines.append('    prices:' if prices else '    prices: {}')
            for field in _PRICE_FIELD_ORDER:
                if field in prices:
                    lines.append(f'      {field}: {_fmt(prices[field])}')
    return '\n'.join(lines) + '\n'


def generate(json_path: Path, out_dir: Path, *, checked_date: date) -> tuple[Path, Path]:
    """Read LiveKit's pricing JSON and write ``livekit.yml`` and ``livekit_scale.yml`` into ``out_dir``."""
    payload = cast('dict[str, Any]', json.loads(Path(json_path).read_text()))
    inference = cast('dict[str, Any]', payload['inference'])
    base_path = out_dir / 'livekit.yml'
    scale_path = out_dir / 'livekit_scale.yml'
    for path, scale in ((base_path, False), (scale_path, True)):
        # Telephony is maintained separately from the inference pricing feed.
        existing = path.read_text() if path.exists() else ''
        manual = [block for block in existing.split('  - id: ')[1:] if 'telephony_kminutes:' in block]
        rendered = render_yaml(build_provider(inference, scale=scale, checked_date=checked_date))
        header, *blocks = rendered.split('  - id: ')
        blocks = sorted([*blocks, *manual], key=lambda block: block.splitlines()[0])
        path.write_text(header + ''.join('  - id: ' + block for block in blocks))
    return base_path, scale_path


def livekit_gen() -> None:
    """Generate the livekit and livekit-scale provider YAMLs from LiveKit's pricing JSON."""
    json_path = Path(os.environ.get('LIVEKIT_PRICING_JSON', str(_DEFAULT_JSON)))
    if os.environ.get('REFRESH') == '1':
        from .livekit_source import refresh

        payload = refresh(json.loads(json_path.read_text()), date.today())
        json_path.write_text(json.dumps(payload, indent=2) + '\n')
    base_path, scale_path = generate(json_path, package_dir / 'providers', checked_date=date.today())
    print(f'wrote {base_path.relative_to(root_dir)} and {scale_path.relative_to(root_dir)}')
