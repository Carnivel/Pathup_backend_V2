import copy
import json
import re
import uuid
from urllib.parse import urlparse
from bs4 import BeautifulSoup
from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils.text import slugify

# Formal block schema inventory:
# - V1 (7 keys): legacy editorial core blocks
# - V2 (14 keys): Phase 3 extended blocks
# - V3 (1 key + runs/alignment/nesting/snapshot_meta extensions): Article Editor V2 P0 blocks
V1_BLOCK_TYPES = {
    'section_heading',
    'paragraph',
    'list',
    'table',
    'callout',
    'image',
    'college_embed',
}

V2_BLOCK_TYPES = {
    'heading',
    'bullet_list',
    'ordered_list',
    'image_gallery',
    'video_embed',
    'comparison_table',
    'quotation',
    'faq',
    'college_card',
    'course_card',
    'data_chart',
    'related_articles',
    'cta',
    'table_of_contents',
}

V3_BLOCK_TYPES = {
    'divider',
}

# V4 (9 keys): Article Editor V2 P1 educational & governance blocks
V4_BLOCK_TYPES = {
    'college_comparison',
    'fee_structure',
    'placement_stats',
    'cutoff_table',
    'admission_timeline',
    'eligibility_criteria',
    'entrance_exam',
    'scholarship_info',
    'source_reference',
}

ALLOWED_BLOCK_TYPES = V1_BLOCK_TYPES | V2_BLOCK_TYPES | V3_BLOCK_TYPES | V4_BLOCK_TYPES
ALLOWED_TIMELINE_STATUSES = {'upcoming', 'active', 'completed', 'tentative'}

ALLOWED_CALLOUT_VARIANTS = {'info', 'warning', 'tip'}
ALLOWED_LIST_STYLES = {'bullet', 'ordered'}
ALLOWED_CHART_TYPES = {'bar', 'line', 'pie'}
ALLOWED_CTA_VARIANTS = {'primary', 'outline', 'subtle'}
ALLOWED_ALIGNMENTS = {'left', 'center', 'right'}
ALLOWED_IMAGE_ALIGNMENTS = {'left', 'center', 'right', 'wide'}
ALLOWED_DIVIDER_STYLES = {'solid', 'dashed', 'subtle'}
ALLOWED_MARK_TYPES = {
    'bold',
    'italic',
    'underline',
    'strike',
    'code',
    'superscript',
    'subscript',
    'link',
    'cite',
}
ALLOWED_LINK_TARGETS = {'_blank', '_self'}
ALLOWED_VIDEO_HOSTS = {
    'youtube.com',
    'www.youtube.com',
    'm.youtube.com',
    'youtu.be',
    'youtube-nocookie.com',
    'www.youtube-nocookie.com',
    'vimeo.com',
    'player.vimeo.com',
}

MAX_BLOCKS_PER_ARTICLE = 400
MAX_BODY_BLOCKS_BYTES = 2 * 1024 * 1024
MAX_LIST_DEPTH = 4
MAX_TEXT_LENGTH = 20000
MAX_RUNS_PER_FIELD = 500


def is_safe_url(value: str, allow_relative: bool = True) -> bool:
    """Reject javascript:, data:, vbscript:, protocol-relative //, and malformed URLs."""
    if not isinstance(value, str):
        return False
    url = value.strip()
    if not url:
        return False
    if allow_relative and url.startswith('/') and not url.startswith('//'):
        return True
    parsed = urlparse(url)
    return parsed.scheme in ('http', 'https') and bool(parsed.netloc)


def is_safe_video_url(value: str) -> bool:
    """Strict https YouTube/Vimeo host validation for video embeds (http fallback only in draft if http/https)."""
    if not is_safe_url(value, allow_relative=False):
        return False
    parsed = urlparse(value.strip())
    host = (parsed.hostname or '').lower()
    return host in ALLOWED_VIDEO_HOSTS


def _clean_text(value, field_name: str, max_len: int = MAX_TEXT_LENGTH, allow_empty: bool = False) -> str:
    if value is None:
        value = ''
    if not isinstance(value, str):
        raise ValidationError(f"'{field_name}' must be a string.")
    text = value.strip()
    if not allow_empty and not text:
        raise ValidationError(f"'{field_name}' cannot be empty.")
    if len(text) > max_len:
        raise ValidationError(f"'{field_name}' exceeds maximum length of {max_len} characters.")
    return text


def _clean_run_text(value, field_name: str, max_len: int = MAX_TEXT_LENGTH) -> str:
    """Preserve meaningful boundary spaces inside inline runs while rejecting non-strings and oversized values."""
    if value is None:
        return ''
    if not isinstance(value, str):
        raise ValidationError(f"'{field_name}' must be a string.")
    if len(value) > max_len:
        raise ValidationError(f"'{field_name}' exceeds maximum length of {max_len} characters.")
    return value


def _validate_and_normalize_runs(
    raw_runs,
    field_prefix: str,
    *,
    max_len: int = MAX_TEXT_LENGTH,
    valid_claim_ids: set[int] | None = None,
    allow_empty: bool = False,
) -> tuple[list, str]:
    """
    Validate structured inline formatting runs and deterministically compute the authoritative plain-text mirror.
    Prevents XSS via strict mark allowlists & URL safety checks.
    """
    if not isinstance(raw_runs, list):
        raise ValidationError(f"{field_prefix}.runs must be an array.")
    if len(raw_runs) > MAX_RUNS_PER_FIELD:
        raise ValidationError(f"{field_prefix}.runs exceeds maximum segments ({MAX_RUNS_PER_FIELD}).")

    cleaned_runs = []
    total_chars = 0
    for r_idx, raw_run in enumerate(raw_runs):
        if not isinstance(raw_run, dict):
            raise ValidationError(f"{field_prefix}.runs[{r_idx}] must be an object.")
        run_text = _clean_run_text(raw_run.get('text', ''), f"{field_prefix}.runs[{r_idx}].text", max_len=max_len)
        total_chars += len(run_text)
        if total_chars > max_len:
            raise ValidationError(f"{field_prefix} combined run length exceeds {max_len} characters.")

        raw_marks = raw_run.get('marks') or []
        if not isinstance(raw_marks, list):
            raise ValidationError(f"{field_prefix}.runs[{r_idx}].marks must be an array.")

        cleaned_marks = []
        seen_simple_marks = set()
        for m_idx, raw_mark in enumerate(raw_marks[:12]):
            if not isinstance(raw_mark, dict):
                raise ValidationError(f"{field_prefix}.runs[{r_idx}].marks[{m_idx}] must be an object.")
            m_type = raw_mark.get('type')
            if m_type not in ALLOWED_MARK_TYPES:
                raise ValidationError(f"{field_prefix} uses unsupported mark type '{m_type}'.")

            attrs = raw_mark.get('attrs') if isinstance(raw_mark.get('attrs'), dict) else {}
            if m_type == 'link':
                href = str(attrs.get('href') or raw_mark.get('href') or '').strip()
                if not is_safe_url(href, allow_relative=True):
                    raise ValidationError(f"{field_prefix} link mark has unsafe or invalid href.")
                target = attrs.get('target') or ('_self' if href.startswith('/') else '_blank')
                if target not in ALLOWED_LINK_TARGETS:
                    target = '_self' if href.startswith('/') else '_blank'
                mark_obj = {
                    'type': 'link',
                    'attrs': {
                        'href': href[:500],
                        'target': target,
                        'rel': 'noopener noreferrer' if target == '_blank' and not href.startswith('/') else '',
                    },
                }
                cleaned_marks.append(mark_obj)
            elif m_type == 'cite':
                raw_cid = attrs.get('claim_id', raw_mark.get('claim_id'))
                if not isinstance(raw_cid, int) or raw_cid <= 0:
                    raise ValidationError(f"{field_prefix} cite mark requires a positive integer claim_id.")
                if valid_claim_ids is not None and raw_cid not in valid_claim_ids:
                    raise ValidationError(
                        f"{field_prefix} references claim #{raw_cid} which does not belong to this revision."
                    )
                cleaned_marks.append({'type': 'cite', 'attrs': {'claim_id': raw_cid}})
            else:
                if m_type not in seen_simple_marks:
                    seen_simple_marks.add(m_type)
                    cleaned_marks.append({'type': m_type})

        if not run_text and not cleaned_marks:
            continue
        entry = {'text': run_text}
        if cleaned_marks:
            entry['marks'] = cleaned_marks
        cleaned_runs.append(entry)

    plain_text = ''.join(r['text'] for r in cleaned_runs).strip()
    if not allow_empty and not plain_text:
        raise ValidationError(f"'{field_prefix}' cannot be empty.")
    return cleaned_runs, plain_text


def _runs_to_plain_text(runs: list) -> str:
    return ''.join(str(r.get('text', '')) for r in (runs or []) if isinstance(r, dict)).strip()


def _normalize_rich_or_plain_text(
    container: dict,
    *,
    text_key: str = 'text',
    runs_key: str = 'runs',
    field_prefix: str,
    max_len: int = MAX_TEXT_LENGTH,
    allow_empty: bool = False,
    valid_claim_ids: set[int] | None = None,
) -> tuple[str, list | None]:
    raw_runs = container.get(runs_key)
    if raw_runs is not None:
        cleaned_runs, plain_text = _validate_and_normalize_runs(
            raw_runs,
            field_prefix,
            max_len=max_len,
            valid_claim_ids=valid_claim_ids,
            allow_empty=allow_empty,
        )
        return plain_text, cleaned_runs
    plain_text = _clean_text(container.get(text_key, ''), f"{field_prefix}.{text_key}", max_len=max_len, allow_empty=allow_empty)
    return plain_text, None


def _normalize_list_nodes(
    raw_nodes,
    field_prefix: str,
    *,
    depth: int = 1,
    allow_empty: bool = False,
    valid_claim_ids: set[int] | None = None,
) -> tuple[list, list, list]:
    """
    Validate hierarchical nested list nodes up to MAX_LIST_DEPTH (4).
    Returns (cleaned_nodes, flattened_items, flattened_item_runs).
    """
    if depth > MAX_LIST_DEPTH:
        raise ValidationError(f"{field_prefix} exceeds maximum list nesting depth of {MAX_LIST_DEPTH}.")
    if not isinstance(raw_nodes, list):
        raise ValidationError(f"{field_prefix} nodes must be an array.")

    cleaned_nodes = []
    flat_items = []
    flat_runs = []

    for n_idx, raw_node in enumerate(raw_nodes[:100]):
        if not isinstance(raw_node, dict):
            raise ValidationError(f"{field_prefix}.nodes[{n_idx}] must be an object.")
        node_text, node_runs = _normalize_rich_or_plain_text(
            raw_node,
            text_key='text',
            runs_key='runs',
            field_prefix=f"{field_prefix}.nodes[{n_idx}]",
            max_len=1000,
            allow_empty=allow_empty or bool(raw_node.get('children')),
            valid_claim_ids=valid_claim_ids,
        )
        node_out = {'text': node_text}
        if node_runs is not None:
            node_out['runs'] = node_runs
        if node_text or node_runs is not None:
            flat_items.append(node_text)
            flat_runs.append(node_runs or ([{'text': node_text}] if node_text else []))

        raw_children = raw_node.get('children')
        if raw_children:
            c_nodes, c_flat, c_runs = _normalize_list_nodes(
                raw_children,
                f"{field_prefix}.nodes[{n_idx}].children",
                depth=depth + 1,
                allow_empty=allow_empty,
                valid_claim_ids=valid_claim_ids,
            )
            if c_nodes:
                node_out['children'] = c_nodes
                flat_items.extend(c_flat)
                flat_runs.extend(c_runs)
        cleaned_nodes.append(node_out)

    return cleaned_nodes, flat_items, flat_runs


def _validate_extra_dict(raw_extra, prefix: str) -> dict | None:
    if raw_extra is None:
        return None
    if not isinstance(raw_extra, dict):
        raise ValidationError(f"{prefix}.extra must be an object.")
    # Guard against scriptable strings anywhere in extra metadata
    serialized = json.dumps(raw_extra)
    if len(serialized.encode('utf-8')) > 16384:
        raise ValidationError(f"{prefix}.extra exceeds 16KB metadata cap.")
    lowered = serialized.lower()
    if 'javascript:' in lowered or 'vbscript:' in lowered or 'data:text/html' in lowered:
        raise ValidationError(f"{prefix}.extra contains unsafe protocol data.")
    return copy.deepcopy(raw_extra)


def _validate_snapshot_meta(raw_meta, prefix: str) -> dict | None:
    if raw_meta is None:
        return None
    if not isinstance(raw_meta, dict):
        raise ValidationError(f"{prefix}.snapshot_meta must be an object.")
    out = {}
    for key in ('entity_type', 'verification_status', 'academic_year', 'verified_at', 'snapshot_created_at'):
        val = raw_meta.get(key)
        if val is not None:
            out[key] = _clean_text(str(val), f"{prefix}.snapshot_meta.{key}", max_len=80, allow_empty=True)
    for int_key in ('entity_id', 'source_record_version'):
        val = raw_meta.get(int_key)
        if val is not None:
            if not isinstance(val, int) or val <= 0:
                raise ValidationError(f"{prefix}.snapshot_meta.{int_key} must be a positive integer.")
            out[int_key] = val
    return out


def _ensure_unique_anchor(base_text: str, used_ids: set, explicit_id: str = '') -> str:
    candidate = slugify(explicit_id or base_text) or f"section-{len(used_ids) + 1}"
    candidate = candidate[:80]
    unique_id = candidate
    counter = 2
    while unique_id in used_ids:
        suffix = f"-{counter}"
        unique_id = f"{candidate[:80 - len(suffix)]}{suffix}"
        counter += 1
    used_ids.add(unique_id)
    return unique_id


def _normalize_image_entry(block: dict, prefix: str, *, strict: bool = True) -> dict:
    asset_id = block.get('asset_id')
    asset_version_id = block.get('asset_version_id')
    url = (block.get('url') or '').strip()
    if asset_id is not None:
        if not isinstance(asset_id, int) or asset_id <= 0:
            raise ValidationError(f"{prefix} asset_id must be a positive integer.")
    elif url:
        if not is_safe_url(url, allow_relative=True):
            raise ValidationError(f"{prefix} image requires a valid asset_id or safe http(s)/relative URL.")
    elif strict:
        raise ValidationError(f"{prefix} image requires a valid asset_id or safe http(s)/relative URL.")

    if asset_version_id is not None and (not isinstance(asset_version_id, int) or asset_version_id <= 0):
        raise ValidationError(f"{prefix} asset_version_id must be a positive integer.")
    alt = _clean_text(block.get('alt', ''), f'{prefix}.alt', max_len=255, allow_empty=not strict)
    caption = _clean_text(block.get('caption', ''), f'{prefix}.caption', max_len=300, allow_empty=True)
    entry = {
        'asset_id': asset_id,
        'url': url,
        'alt': alt,
        'caption': caption,
    }
    if asset_version_id is not None:
        entry['asset_version_id'] = asset_version_id
    align = block.get('align')
    if align is not None and align != '':
        if align not in ALLOWED_IMAGE_ALIGNMENTS:
            raise ValidationError(f"{prefix}.align must be one of {sorted(ALLOWED_IMAGE_ALIGNMENTS)}.")
        entry['align'] = align
    return entry


def has_schema_v3_features(blocks: list | None) -> bool:
    """Detect whether body_blocks uses any Schema v3+ structure requiring Article Editor V2."""
    for blk in blocks or []:
        if not isinstance(blk, dict):
            continue
        if blk.get('type') in (V3_BLOCK_TYPES | V4_BLOCK_TYPES) or blk.get('type') not in ALLOWED_BLOCK_TYPES:
            return True
        if any(k in blk for k in ('runs', 'item_runs', 'header_runs', 'row_runs', 'nodes', 'align', 'has_header_row', 'snapshot_meta', 'extra', 'options')):
            return True
        if blk.get('type') == 'faq':
            for item in blk.get('items') or []:
                if isinstance(item, dict) and 'answer_runs' in item:
                    return True
    return False


def has_schema_v4_features(blocks: list | None) -> bool:
    """Detect whether body_blocks uses any Schema v4 (P1) educational block or chart options."""
    for blk in blocks or []:
        if not isinstance(blk, dict):
            continue
        if blk.get('type') in V4_BLOCK_TYPES:
            return True
        if blk.get('type') == 'data_chart' and isinstance(blk.get('options'), dict) and blk.get('options'):
            return True
    return False


def _clean_str_list(raw_list, prefix: str, *, max_items: int = 20, max_len: int = 200, allow_empty: bool = True) -> list[str]:
    if raw_list is None:
        return []
    if not isinstance(raw_list, list):
        raise ValidationError(f"{prefix} must be a list.")
    cleaned = []
    for i, val in enumerate(raw_list[:max_items]):
        txt = _clean_text(str(val or ''), f"{prefix}[{i}]", max_len=max_len, allow_empty=allow_empty)
        if txt or not allow_empty:
            cleaned.append(txt)
    return cleaned


def _clean_optional_pos_int(val, prefix: str, *, required: bool = False) -> int | None:
    if val is None or val == '':
        if required:
            raise ValidationError(f"{prefix} requires a valid positive integer.")
        return None
    if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
        raise ValidationError(f"{prefix} must be a positive integer.")
    return val


def validate_and_normalize_blocks(
    raw_blocks,
    *,
    strict: bool = True,
    valid_claim_ids: set[int] | None = None,
    existing_blocks: list | None = None,
) -> list:
    """
    Authoritative server-side validator & normalizer for Schema v1, v2, and v3 body blocks.
    - `strict=False` (draft autosave): permits empty alt text / placeholder cells mid-edit
      while strictly rejecting unsafe URLs, disallowed block types, XSS marks, oversized payloads,
      deep nesting > 4, invalid claim references, and malformed entities.
    - `strict=True` (submit/approve/schedule/publish): requires full editorial completeness.
    - Unknown block types are preserved read-only ONLY if already persisted on the revision.
    """
    if raw_blocks is None:
        return []
    if not isinstance(raw_blocks, list):
        raise ValidationError("body_blocks must be a JSON array.")
    if len(raw_blocks) > MAX_BLOCKS_PER_ARTICLE:
        raise ValidationError(f"body_blocks cannot exceed {MAX_BLOCKS_PER_ARTICLE} blocks.")

    raw_bytes = len(json.dumps(raw_blocks, ensure_ascii=False).encode('utf-8'))
    if raw_bytes > MAX_BODY_BLOCKS_BYTES:
        raise ValidationError(f"body_blocks payload exceeds {MAX_BODY_BLOCKS_BYTES // (1024 * 1024)} MB limit.")

    existing_unknown_by_id = {
        b.get('id'): b
        for b in (existing_blocks or [])
        if isinstance(b, dict) and b.get('id') and b.get('type') not in ALLOWED_BLOCK_TYPES
    }

    normalized = []
    used_anchors = set()
    used_block_ids = set()

    for idx, block in enumerate(raw_blocks):
        if not isinstance(block, dict):
            raise ValidationError(f"Block {idx} must be an object.")
        b_type = block.get('type')

        raw_id = block.get('id')
        if not isinstance(raw_id, str) or not raw_id.strip():
            block_id = f"blk-{uuid.uuid4().hex[:10]}"
        else:
            block_id = re.sub(r'[^a-zA-Z0-9_-]', '-', raw_id.strip())[:80]
        while block_id in used_block_ids:
            block_id = f"blk-{uuid.uuid4().hex[:10]}"
        used_block_ids.add(block_id)

        if b_type not in ALLOWED_BLOCK_TYPES:
            if isinstance(raw_id, str) and raw_id.strip() in existing_unknown_by_id:
                preserved = copy.deepcopy(existing_unknown_by_id[raw_id.strip()])
                normalized.append(preserved)
                continue
            raise ValidationError(f"Block {idx} has unsupported type '{b_type}'.")

        extra_meta = _validate_extra_dict(block.get('extra'), f'blocks[{idx}]')

        if b_type in ('section_heading', 'heading'):
            text, runs = _normalize_rich_or_plain_text(
                block,
                field_prefix=f'blocks[{idx}]',
                max_len=240,
                allow_empty=not strict,
                valid_claim_ids=valid_claim_ids,
            )
            level = block.get('level', 2)
            valid_levels = (2, 3) if b_type == 'section_heading' else (2, 3, 4, 5, 6)
            if level not in valid_levels:
                raise ValidationError(f"Block {idx} heading level must be in {valid_levels}.")
            anchor = _ensure_unique_anchor(text, used_anchors, block.get('anchor', ''))
            out = {
                'id': block_id,
                'type': b_type,
                'level': level,
                'text': text,
                'anchor': anchor,
            }
            if runs is not None:
                out['runs'] = runs
            align = block.get('align')
            if align is not None and align != '':
                if align not in ALLOWED_ALIGNMENTS:
                    raise ValidationError(f"Block {idx} align must be one of {sorted(ALLOWED_ALIGNMENTS)}.")
                out['align'] = align
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'paragraph':
            text, runs = _normalize_rich_or_plain_text(
                block,
                field_prefix=f'blocks[{idx}]',
                max_len=MAX_TEXT_LENGTH,
                allow_empty=not strict,
                valid_claim_ids=valid_claim_ids,
            )
            emphasis_lead = _clean_text(
                block.get('lead', ''), f'blocks[{idx}].lead', max_len=240, allow_empty=True
            )
            item = {'id': block_id, 'type': 'paragraph', 'text': text}
            if runs is not None:
                item['runs'] = runs
            if emphasis_lead:
                item['lead'] = emphasis_lead
            align = block.get('align')
            if align is not None and align != '':
                if align not in ALLOWED_ALIGNMENTS:
                    raise ValidationError(f"Block {idx} align must be one of {sorted(ALLOWED_ALIGNMENTS)}.")
                item['align'] = align
            if extra_meta is not None:
                item['extra'] = extra_meta
            normalized.append(item)

        elif b_type in ('list', 'bullet_list', 'ordered_list'):
            if b_type == 'list':
                style = block.get('style', 'bullet')
                if style not in ALLOWED_LIST_STYLES:
                    raise ValidationError(f"Block {idx} list style must be 'bullet' or 'ordered'.")
            else:
                style = 'ordered' if b_type == 'ordered_list' else 'bullet'

            raw_nodes = block.get('nodes')
            if raw_nodes is not None:
                cleaned_nodes, flat_items, flat_runs = _normalize_list_nodes(
                    raw_nodes,
                    f'blocks[{idx}]',
                    allow_empty=not strict,
                    valid_claim_ids=valid_claim_ids,
                )
                if strict and not any(it for it in flat_items):
                    raise ValidationError(f"Block {idx} list must contain at least one item.")
                entry = {'id': block_id, 'type': b_type, 'items': flat_items or [''], 'nodes': cleaned_nodes}
                if flat_runs:
                    entry['item_runs'] = flat_runs
            else:
                raw_item_runs = block.get('item_runs')
                items = block.get('items')
                if raw_item_runs is not None:
                    if not isinstance(raw_item_runs, list):
                        raise ValidationError(f"Block {idx} item_runs must be an array.")
                    if strict and not raw_item_runs:
                        raise ValidationError(f"Block {idx} list must contain at least one item.")
                    clean_item_runs = []
                    clean_items = []
                    for i, r_list in enumerate(raw_item_runs[:100]):
                        r_norm, r_text = _validate_and_normalize_runs(
                            r_list,
                            f'blocks[{idx}].item_runs[{i}]',
                            max_len=1000,
                            valid_claim_ids=valid_claim_ids,
                            allow_empty=not strict,
                        )
                        clean_item_runs.append(r_norm)
                        clean_items.append(r_text)
                    entry = {'id': block_id, 'type': b_type, 'items': clean_items, 'item_runs': clean_item_runs}
                else:
                    if not isinstance(items, list) or (strict and not items):
                        raise ValidationError(f"Block {idx} list must contain at least one item.")
                    clean_items = [
                        _clean_text(entry_val, f'blocks[{idx}].items[{i}]', max_len=1000, allow_empty=not strict)
                        for i, entry_val in enumerate(items[:100])
                    ]
                    if strict and not any(clean_items):
                        raise ValidationError(f"Block {idx} list must contain at least one non-empty item.")
                    entry = {'id': block_id, 'type': b_type, 'items': clean_items}

            if b_type == 'list':
                entry['style'] = style
            if extra_meta is not None:
                entry['extra'] = extra_meta
            normalized.append(entry)

        elif b_type == 'divider':
            d_style = block.get('style', 'solid')
            if d_style not in ALLOWED_DIVIDER_STYLES:
                raise ValidationError(f"Block {idx} divider style must be one of {sorted(ALLOWED_DIVIDER_STYLES)}.")
            out = {'id': block_id, 'type': 'divider', 'style': d_style}
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type in ('table', 'comparison_table'):
            headers = block.get('headers')
            raw_header_runs = block.get('header_runs')
            rows = block.get('rows')
            raw_row_runs = block.get('row_runs')

            if not strict and headers is None and raw_header_runs is None:
                headers = []
            if not strict and rows is None and raw_row_runs is None:
                rows = []

            if raw_header_runs is not None:
                if not isinstance(raw_header_runs, list) or (strict and not raw_header_runs):
                    raise ValidationError(f"Block {idx} table requires non-empty headers.")
                if len(raw_header_runs) > 12:
                    raise ValidationError(f"Block {idx} table headers cannot exceed 12 columns.")
                clean_header_runs = []
                clean_headers = []
                for h_idx, h_runs in enumerate(raw_header_runs):
                    h_norm, h_text = _validate_and_normalize_runs(
                        h_runs,
                        f'blocks[{idx}].header_runs[{h_idx}]',
                        max_len=160,
                        valid_claim_ids=valid_claim_ids,
                        allow_empty=not strict,
                    )
                    clean_header_runs.append(h_norm)
                    clean_headers.append(h_text)
            else:
                if not isinstance(headers, list) or (strict and not headers):
                    raise ValidationError(f"Block {idx} table requires non-empty headers.")
                if len(headers) > 12:
                    raise ValidationError(f"Block {idx} table headers cannot exceed 12 columns.")
                clean_headers = [
                    _clean_text(h, f'blocks[{idx}].headers[{i}]', max_len=160, allow_empty=not strict)
                    for i, h in enumerate(headers)
                ]
                clean_header_runs = None

            if strict and not any(clean_headers):
                raise ValidationError(f"Block {idx} table requires non-empty header text.")

            if raw_row_runs is not None:
                if not isinstance(raw_row_runs, list):
                    raise ValidationError(f"Block {idx} row_runs must be an array.")
                clean_row_runs = []
                clean_rows = []
                for r_idx, row_cells in enumerate(raw_row_runs[:200]):
                    if not isinstance(row_cells, list) or len(row_cells) != len(clean_headers):
                        raise ValidationError(
                            f"Block {idx} row {r_idx} must match header column count ({len(clean_headers)})."
                        )
                    c_runs_row = []
                    c_text_row = []
                    for c_idx, cell_runs in enumerate(row_cells):
                        cr, ct = _validate_and_normalize_runs(
                            cell_runs,
                            f'blocks[{idx}].row_runs[{r_idx}][{c_idx}]',
                            max_len=500,
                            valid_claim_ids=valid_claim_ids,
                            allow_empty=True,
                        )
                        c_runs_row.append(cr)
                        c_text_row.append(ct)
                    clean_row_runs.append(c_runs_row)
                    clean_rows.append(c_text_row)
            else:
                if not isinstance(rows, list):
                    raise ValidationError(f"Block {idx} table rows must be an array.")
                clean_rows = []
                clean_row_runs = None
                for r_idx, row in enumerate(rows[:200]):
                    if not isinstance(row, list) or len(row) != len(clean_headers):
                        raise ValidationError(
                            f"Block {idx} row {r_idx} must match header column count ({len(clean_headers)})."
                        )
                    clean_rows.append([
                        _clean_text(cell, f'blocks[{idx}].rows[{r_idx}][{c_idx}]', max_len=500, allow_empty=True)
                        for c_idx, cell in enumerate(row)
                    ])

            caption = _clean_text(block.get('caption', ''), f'blocks[{idx}].caption', max_len=240, allow_empty=True)
            item = {
                'id': block_id,
                'type': b_type,
                'caption': caption,
                'headers': clean_headers,
                'rows': clean_rows,
            }
            if clean_header_runs is not None:
                item['header_runs'] = clean_header_runs
            if clean_row_runs is not None:
                item['row_runs'] = clean_row_runs
            if 'has_header_row' in block:
                item['has_header_row'] = bool(block['has_header_row'])
            if b_type == 'comparison_table' and block.get('highlight_col') not in (None, ''):
                try:
                    item['highlight_col'] = int(block['highlight_col'])
                except (TypeError, ValueError) as exc:
                    raise ValidationError(f"Block {idx} highlight_col must be an integer.") from exc
            if extra_meta is not None:
                item['extra'] = extra_meta
            normalized.append(item)

        elif b_type == 'callout':
            variant = block.get('variant', 'info')
            if variant not in ALLOWED_CALLOUT_VARIANTS:
                raise ValidationError(f"Block {idx} callout variant must be one of {sorted(ALLOWED_CALLOUT_VARIANTS)}.")
            title = _clean_text(block.get('title', ''), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            text, runs = _normalize_rich_or_plain_text(
                block,
                field_prefix=f'blocks[{idx}]',
                max_len=4000,
                allow_empty=not strict,
                valid_claim_ids=valid_claim_ids,
            )
            out = {'id': block_id, 'type': 'callout', 'variant': variant, 'title': title, 'text': text}
            if runs is not None:
                out['runs'] = runs
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'image':
            img_data = _normalize_image_entry(block, f'blocks[{idx}]', strict=strict)
            out = {'id': block_id, 'type': 'image', **img_data}
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'image_gallery':
            raw_items = block.get('items')
            if not isinstance(raw_items, list) or (strict and not raw_items):
                raise ValidationError(f"Block {idx} image_gallery requires at least one image.")
            clean_items = [
                _normalize_image_entry(it, f'blocks[{idx}].items[{i}]', strict=strict)
                for i, it in enumerate((raw_items or [])[:20])
            ]
            caption = _clean_text(block.get('caption', ''), f'blocks[{idx}].caption', max_len=300, allow_empty=True)
            out = {'id': block_id, 'type': 'image_gallery', 'caption': caption, 'items': clean_items}
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'video_embed':
            url = (block.get('url') or '').strip()
            if url:
                if not is_safe_url(url, allow_relative=False):
                    raise ValidationError(f"Block {idx} video_embed requires a valid http(s) URL.")
                if strict and not is_safe_video_url(url):
                    raise ValidationError(f"Block {idx} video_embed must use an allowed YouTube or Vimeo host.")
            elif strict:
                raise ValidationError(f"Block {idx} video_embed requires a valid http(s) URL.")
            title = _clean_text(block.get('title', ''), f'blocks[{idx}].title', max_len=200, allow_empty=True)
            caption = _clean_text(block.get('caption', ''), f'blocks[{idx}].caption', max_len=300, allow_empty=True)
            out = {'id': block_id, 'type': 'video_embed', 'url': url, 'title': title, 'caption': caption}
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'quotation':
            text, runs = _normalize_rich_or_plain_text(
                block,
                field_prefix=f'blocks[{idx}]',
                max_len=2000,
                allow_empty=not strict,
                valid_claim_ids=valid_claim_ids,
            )
            attribution = _clean_text(block.get('attribution', ''), f'blocks[{idx}].attribution', max_len=200, allow_empty=True)
            src_url = (block.get('source_url') or '').strip()
            if src_url and not is_safe_url(src_url, allow_relative=True):
                raise ValidationError(f"Block {idx} quotation source_url is unsafe.")
            out = {
                'id': block_id,
                'type': 'quotation',
                'text': text,
                'attribution': attribution,
                'source_url': src_url,
            }
            if runs is not None:
                out['runs'] = runs
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'faq':
            raw_items = block.get('items')
            if not isinstance(raw_items, list) or (strict and not raw_items):
                raise ValidationError(f"Block {idx} faq block requires at least one item.")
            cleaned = []
            for i, it in enumerate((raw_items or [])[:30]):
                if not isinstance(it, dict):
                    raise ValidationError(f"Block {idx} faq item {i} must be an object.")
                q_text = _clean_text(it.get('question', ''), f'blocks[{idx}].items[{i}].question', max_len=300, allow_empty=not strict)
                ans_text, ans_runs = _normalize_rich_or_plain_text(
                    it,
                    text_key='answer',
                    runs_key='answer_runs',
                    field_prefix=f'blocks[{idx}].items[{i}]',
                    max_len=4000,
                    allow_empty=not strict,
                    valid_claim_ids=valid_claim_ids,
                )
                faq_row = {'question': q_text, 'answer': ans_text}
                if ans_runs is not None:
                    faq_row['answer_runs'] = ans_runs
                cleaned.append(faq_row)
            title = _clean_text(block.get('title', ''), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            out = {'id': block_id, 'type': 'faq', 'title': title, 'items': cleaned}
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type in ('college_embed', 'college_card'):
            college_id = block.get('college_id')
            reference = block.get('catalog_reference')
            if strict and not reference and (not isinstance(college_id, int) or college_id <= 0):
                raise ValidationError(f"Block {idx} {b_type} requires a valid integer college_id.")
            if not strict and college_id is not None and (not isinstance(college_id, int) or college_id <= 0):
                raise ValidationError(f"Block {idx} {b_type} requires a valid integer college_id.")
            note = _clean_text(block.get('note', ''), f'blocks[{idx}].note', max_len=500, allow_empty=True)
            out = {'id': block_id, 'type': b_type, 'college_id': college_id, 'note': note}
            if reference:
                if not getattr(settings, 'PATHUP_PHASE3A_COMPATIBILITY', False):
                    raise ValidationError('The verified catalog reference is unavailable for this application profile.')
                from core_v2.article_references import validate_block_reference
                out['catalog_label'] = validate_block_reference(reference, 'college', college_id)
                out['catalog_reference'] = reference
            snap = _validate_snapshot_meta(block.get('snapshot_meta'), f'blocks[{idx}]')
            if snap is not None:
                out['snapshot_meta'] = snap
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'course_card':
            course_id = block.get('course_id')
            reference = block.get('catalog_reference')
            if strict and not reference and (not isinstance(course_id, int) or course_id <= 0):
                raise ValidationError(f"Block {idx} course_card requires a valid integer course_id.")
            if not strict and course_id is not None and (not isinstance(course_id, int) or course_id <= 0):
                raise ValidationError(f"Block {idx} course_card requires a valid integer course_id.")
            note = _clean_text(block.get('note', ''), f'blocks[{idx}].note', max_len=500, allow_empty=True)
            out = {'id': block_id, 'type': 'course_card', 'course_id': course_id, 'note': note}
            if reference:
                if not getattr(settings, 'PATHUP_PHASE3A_COMPATIBILITY', False):
                    raise ValidationError('The verified catalog reference is unavailable for this application profile.')
                from core_v2.article_references import validate_block_reference
                out['catalog_label'] = validate_block_reference(reference, 'course', course_id)
                out['catalog_reference'] = reference
            snap = _validate_snapshot_meta(block.get('snapshot_meta'), f'blocks[{idx}]')
            if snap is not None:
                out['snapshot_meta'] = snap
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'data_chart':
            ctype = block.get('chart_type', 'bar')
            if ctype not in ALLOWED_CHART_TYPES:
                raise ValidationError(f"Block {idx} chart_type must be bar, line, or pie.")
            title = _clean_text(block.get('title', ''), f'blocks[{idx}].title', max_len=200, allow_empty=True)
            labels = block.get('labels') or []
            datasets = block.get('datasets') or []
            if not isinstance(labels, list) or not isinstance(datasets, list) or (strict and (not labels or not datasets)):
                raise ValidationError(f"Block {idx} data_chart requires non-empty labels and datasets.")
            clean_labels = [_clean_text(str(lb), f'blocks[{idx}].labels[{i}]', max_len=80, allow_empty=not strict) for i, lb in enumerate(labels[:30])]
            clean_datasets = []
            for d_idx, ds in enumerate(datasets[:6]):
                if not isinstance(ds, dict):
                    raise ValidationError(f"Block {idx} dataset {d_idx} must be an object.")
                vals = ds.get('values') or []
                try:
                    parsed_vals = [float(v) for v in vals[:len(clean_labels)]]
                except (TypeError, ValueError) as exc:
                    raise ValidationError(f"Block {idx} dataset {d_idx} values must be numeric.") from exc
                clean_datasets.append({
                    'label': _clean_text(str(ds.get('label', 'Series')), f'blocks[{idx}].datasets[{d_idx}].label', max_len=80, allow_empty=not strict),
                    'values': parsed_vals,
                })
            out = {
                'id': block_id,
                'type': 'data_chart',
                'chart_type': ctype,
                'title': title,
                'labels': clean_labels,
                'datasets': clean_datasets,
            }
            raw_opts = block.get('options')
            if isinstance(raw_opts, dict):
                out['options'] = {
                    'stacked': bool(raw_opts.get('stacked', False)),
                    'unit': _clean_text(raw_opts.get('unit', ''), f'blocks[{idx}].options.unit', max_len=24, allow_empty=True),
                    'subtitle': _clean_text(raw_opts.get('subtitle', ''), f'blocks[{idx}].options.subtitle', max_len=200, allow_empty=True),
                }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'related_articles':
            slugs = [slugify(str(s)) for s in (block.get('slugs') or [])[:10] if slugify(str(s))]
            if strict and not slugs:
                raise ValidationError(f"Block {idx} related_articles requires at least one article slug.")
            title = _clean_text(block.get('title', 'Related Guides'), f'blocks[{idx}].title', max_len=160, allow_empty=True)
            out = {'id': block_id, 'type': 'related_articles', 'title': title, 'slugs': slugs}
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'cta':
            title = _clean_text(block.get('title', ''), f'blocks[{idx}].title', max_len=180, allow_empty=not strict)
            desc = _clean_text(block.get('description', ''), f'blocks[{idx}].description', max_len=400, allow_empty=True)
            btn_text = _clean_text(block.get('button_text', 'Explore More'), f'blocks[{idx}].button_text', max_len=60, allow_empty=not strict)
            btn_url = (block.get('button_url') or '').strip()
            if btn_url:
                if not is_safe_url(btn_url, allow_relative=True):
                    raise ValidationError(f"Block {idx} cta button_url must be safe http(s) or relative path.")
            elif strict:
                raise ValidationError(f"Block {idx} cta button_url must be safe http(s) or relative path.")
            variant = block.get('variant', 'primary')
            if variant not in ALLOWED_CTA_VARIANTS:
                variant = 'primary'
            out = {
                'id': block_id,
                'type': 'cta',
                'title': title,
                'description': desc,
                'button_text': btn_text,
                'button_url': btn_url,
                'variant': variant,
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'table_of_contents':
            title = _clean_text(block.get('title', 'In This Guide'), f'blocks[{idx}].title', max_len=120, allow_empty=True)
            raw_max_lvl = block.get('max_level', 3)
            try:
                max_lvl = int(3 if raw_max_lvl in (None, '') else raw_max_lvl)
            except (TypeError, ValueError) as exc:
                raise ValidationError(f"Block {idx} max_level must be an integer.") from exc
            out = {
                'id': block_id,
                'type': 'table_of_contents',
                'title': title or 'In This Guide',
                'max_level': max(2, min(4, max_lvl)),
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'college_comparison':
            title = _clean_text(block.get('title', 'College Comparison'), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            raw_cids = block.get('college_ids') or []
            if not isinstance(raw_cids, list):
                raise ValidationError(f"Block {idx} college_ids must be an array.")
            college_ids = []
            for ci, cid in enumerate(raw_cids[:5]):
                parsed_cid = _clean_optional_pos_int(cid, f'blocks[{idx}].college_ids[{ci}]', required=True)
                if parsed_cid not in college_ids:
                    college_ids.append(parsed_cid)
            if strict and len(college_ids) < 2:
                raise ValidationError(f"Block {idx} college_comparison requires at least 2 colleges.")
            raw_criteria = block.get('criteria') or []
            if not isinstance(raw_criteria, list):
                raise ValidationError(f"Block {idx} criteria must be an array.")
            criteria = []
            for ri, crit in enumerate(raw_criteria[:20]):
                if not isinstance(crit, dict):
                    raise ValidationError(f"Block {idx} criteria[{ri}] must be an object.")
                lbl = _clean_text(crit.get('label', ''), f'blocks[{idx}].criteria[{ri}].label', max_len=120, allow_empty=not strict)
                vals = [_clean_text(str(v or ''), f'blocks[{idx}].criteria[{ri}].values[{vi}]', max_len=240, allow_empty=True) for vi, v in enumerate((crit.get('values') or [])[:5])]
                criteria.append({'label': lbl, 'values': vals})
            verdict = _clean_text(block.get('verdict', ''), f'blocks[{idx}].verdict', max_len=800, allow_empty=True)
            out = {
                'id': block_id,
                'type': 'college_comparison',
                'title': title,
                'college_ids': college_ids,
                'criteria': criteria,
                'verdict': verdict,
            }
            snap = _validate_snapshot_meta(block.get('snapshot_meta'), f'blocks[{idx}]')
            if snap is not None:
                out['snapshot_meta'] = snap
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'fee_structure':
            title = _clean_text(block.get('title', 'Fee Structure'), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            college_id = _clean_optional_pos_int(block.get('college_id'), f'blocks[{idx}].college_id')
            course_id = _clean_optional_pos_int(block.get('course_id'), f'blocks[{idx}].course_id')
            academic_year = _clean_text(block.get('academic_year', ''), f'blocks[{idx}].academic_year', max_len=32, allow_empty=True)
            raw_items = block.get('items') or []
            if not isinstance(raw_items, list) or (strict and not raw_items):
                raise ValidationError(f"Block {idx} fee_structure requires at least one fee item.")
            items = []
            for fi, it in enumerate(raw_items[:30]):
                if not isinstance(it, dict):
                    raise ValidationError(f"Block {idx} fee_structure item {fi} must be an object.")
                items.append({
                    'component': _clean_text(it.get('component', ''), f'blocks[{idx}].items[{fi}].component', max_len=120, allow_empty=not strict),
                    'amount': _clean_text(str(it.get('amount', '')), f'blocks[{idx}].items[{fi}].amount', max_len=60, allow_empty=not strict),
                    'period': _clean_text(it.get('period', 'Annual'), f'blocks[{idx}].items[{fi}].period', max_len=40, allow_empty=True),
                    'notes': _clean_text(it.get('notes', ''), f'blocks[{idx}].items[{fi}].notes', max_len=200, allow_empty=True),
                })
            out = {
                'id': block_id,
                'type': 'fee_structure',
                'title': title,
                'college_id': college_id,
                'course_id': course_id,
                'academic_year': academic_year,
                'items': items,
                'total_note': _clean_text(block.get('total_note', ''), f'blocks[{idx}].total_note', max_len=240, allow_empty=True),
                'disclaimer': _clean_text(block.get('disclaimer', ''), f'blocks[{idx}].disclaimer', max_len=400, allow_empty=True),
            }
            snap = _validate_snapshot_meta(block.get('snapshot_meta'), f'blocks[{idx}]')
            if snap is not None:
                out['snapshot_meta'] = snap
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'placement_stats':
            title = _clean_text(block.get('title', 'Placement Highlights'), f'blocks[{idx}].title', max_len=180, allow_empty=not strict)
            college_id = _clean_optional_pos_int(block.get('college_id'), f'blocks[{idx}].college_id')
            year = _clean_text(str(block.get('year', '')), f'blocks[{idx}].year', max_len=24, allow_empty=not strict)
            placement_rate = _clean_text(str(block.get('placement_rate', '')), f'blocks[{idx}].placement_rate', max_len=32, allow_empty=True)
            average_package = _clean_text(str(block.get('average_package', '')), f'blocks[{idx}].average_package', max_len=48, allow_empty=True)
            highest_package = _clean_text(str(block.get('highest_package', '')), f'blocks[{idx}].highest_package', max_len=48, allow_empty=True)
            median_package = _clean_text(str(block.get('median_package', '')), f'blocks[{idx}].median_package', max_len=48, allow_empty=True)
            if strict and not any([placement_rate, average_package, highest_package, median_package]):
                raise ValidationError(f"Block {idx} placement_stats requires at least one placement metric.")
            out = {
                'id': block_id,
                'type': 'placement_stats',
                'title': title,
                'college_id': college_id,
                'year': year,
                'placement_rate': placement_rate,
                'average_package': average_package,
                'highest_package': highest_package,
                'median_package': median_package,
                'top_recruiters': _clean_str_list(block.get('top_recruiters'), f'blocks[{idx}].top_recruiters', max_items=20, max_len=80),
                'highlights': _clean_str_list(block.get('highlights'), f'blocks[{idx}].highlights', max_items=12, max_len=240),
            }
            snap = _validate_snapshot_meta(block.get('snapshot_meta'), f'blocks[{idx}]')
            if snap is not None:
                out['snapshot_meta'] = snap
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'cutoff_table':
            title = _clean_text(block.get('title', 'Cutoff Ranks'), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            college_id = _clean_optional_pos_int(block.get('college_id'), f'blocks[{idx}].college_id')
            exam_name = _clean_text(block.get('exam_name', ''), f'blocks[{idx}].exam_name', max_len=80, allow_empty=not strict)
            year = _clean_text(str(block.get('year', '')), f'blocks[{idx}].year', max_len=24, allow_empty=not strict)
            round_name = _clean_text(block.get('round_name', ''), f'blocks[{idx}].round_name', max_len=60, allow_empty=True)
            raw_rows = block.get('rows') or []
            if not isinstance(raw_rows, list) or (strict and not raw_rows):
                raise ValidationError(f"Block {idx} cutoff_table requires at least one cutoff row.")
            rows = []
            for ri, row in enumerate(raw_rows[:50]):
                if not isinstance(row, dict):
                    raise ValidationError(f"Block {idx} cutoff row {ri} must be an object.")
                rows.append({
                    'branch_or_program': _clean_text(row.get('branch_or_program', ''), f'blocks[{idx}].rows[{ri}].branch_or_program', max_len=140, allow_empty=not strict),
                    'category': _clean_text(row.get('category', 'General'), f'blocks[{idx}].rows[{ri}].category', max_len=60, allow_empty=True),
                    'quota': _clean_text(row.get('quota', ''), f'blocks[{idx}].rows[{ri}].quota', max_len=60, allow_empty=True),
                    'opening_rank': _clean_text(str(row.get('opening_rank', '')), f'blocks[{idx}].rows[{ri}].opening_rank', max_len=32, allow_empty=True),
                    'closing_rank': _clean_text(str(row.get('closing_rank', '')), f'blocks[{idx}].rows[{ri}].closing_rank', max_len=32, allow_empty=not strict),
                })
            out = {
                'id': block_id,
                'type': 'cutoff_table',
                'title': title,
                'college_id': college_id,
                'exam_name': exam_name,
                'year': year,
                'round_name': round_name,
                'rows': rows,
                'note': _clean_text(block.get('note', ''), f'blocks[{idx}].note', max_len=300, allow_empty=True),
            }
            snap = _validate_snapshot_meta(block.get('snapshot_meta'), f'blocks[{idx}]')
            if snap is not None:
                out['snapshot_meta'] = snap
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'admission_timeline':
            title = _clean_text(block.get('title', 'Admission Timeline'), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            academic_year = _clean_text(block.get('academic_year', ''), f'blocks[{idx}].academic_year', max_len=32, allow_empty=True)
            raw_events = block.get('events') or []
            if not isinstance(raw_events, list) or (strict and not raw_events):
                raise ValidationError(f"Block {idx} admission_timeline requires at least one milestone event.")
            events = []
            for ei, ev in enumerate(raw_events[:25]):
                if not isinstance(ev, dict):
                    raise ValidationError(f"Block {idx} timeline event {ei} must be an object.")
                st = ev.get('status', 'upcoming')
                if st not in ALLOWED_TIMELINE_STATUSES:
                    st = 'upcoming'
                events.append({
                    'phase': _clean_text(ev.get('phase', ''), f'blocks[{idx}].events[{ei}].phase', max_len=140, allow_empty=not strict),
                    'date_label': _clean_text(ev.get('date_label', ''), f'blocks[{idx}].events[{ei}].date_label', max_len=80, allow_empty=not strict),
                    'status': st,
                    'description': _clean_text(ev.get('description', ''), f'blocks[{idx}].events[{ei}].description', max_len=400, allow_empty=True),
                })
            out = {
                'id': block_id,
                'type': 'admission_timeline',
                'title': title,
                'academic_year': academic_year,
                'events': events,
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'eligibility_criteria':
            title = _clean_text(block.get('title', 'Eligibility Criteria'), f'blocks[{idx}].title', max_len=180, allow_empty=True)
            rules = _clean_str_list(block.get('rules'), f'blocks[{idx}].rules', max_items=20, max_len=400, allow_empty=not strict)
            if strict and not rules:
                raise ValidationError(f"Block {idx} eligibility_criteria requires at least one eligibility rule.")
            out = {
                'id': block_id,
                'type': 'eligibility_criteria',
                'title': title,
                'program_name': _clean_text(block.get('program_name', ''), f'blocks[{idx}].program_name', max_len=140, allow_empty=True),
                'min_qualification': _clean_text(block.get('min_qualification', ''), f'blocks[{idx}].min_qualification', max_len=160, allow_empty=True),
                'min_percentage': _clean_text(str(block.get('min_percentage', '')), f'blocks[{idx}].min_percentage', max_len=40, allow_empty=True),
                'age_limit': _clean_text(block.get('age_limit', ''), f'blocks[{idx}].age_limit', max_len=80, allow_empty=True),
                'entrance_exams': _clean_str_list(block.get('entrance_exams'), f'blocks[{idx}].entrance_exams', max_items=15, max_len=80),
                'rules': rules,
                'note': _clean_text(block.get('note', ''), f'blocks[{idx}].note', max_len=400, allow_empty=True),
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'entrance_exam':
            exam_name = _clean_text(block.get('exam_name', ''), f'blocks[{idx}].exam_name', max_len=140, allow_empty=not strict)
            official_url = (block.get('official_url') or '').strip()
            if official_url and not is_safe_url(official_url, allow_relative=False):
                raise ValidationError(f"Block {idx} entrance_exam official_url must be a valid http(s) URL.")
            out = {
                'id': block_id,
                'type': 'entrance_exam',
                'exam_name': exam_name,
                'conducting_body': _clean_text(block.get('conducting_body', ''), f'blocks[{idx}].conducting_body', max_len=140, allow_empty=True),
                'exam_level': _clean_text(block.get('exam_level', ''), f'blocks[{idx}].exam_level', max_len=60, allow_empty=True),
                'mode': _clean_text(block.get('mode', ''), f'blocks[{idx}].mode', max_len=60, allow_empty=True),
                'duration': _clean_text(block.get('duration', ''), f'blocks[{idx}].duration', max_len=60, allow_empty=True),
                'total_marks': _clean_text(str(block.get('total_marks', '')), f'blocks[{idx}].total_marks', max_len=40, allow_empty=True),
                'official_url': official_url,
                'key_dates': _clean_str_list(block.get('key_dates'), f'blocks[{idx}].key_dates', max_items=12, max_len=160),
                'summary': _clean_text(block.get('summary', ''), f'blocks[{idx}].summary', max_len=800, allow_empty=True),
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'scholarship_info':
            title = _clean_text(block.get('title', ''), f'blocks[{idx}].title', max_len=180, allow_empty=not strict)
            app_url = (block.get('application_url') or '').strip()
            if app_url and not is_safe_url(app_url, allow_relative=True):
                raise ValidationError(f"Block {idx} scholarship_info application_url must be a safe http(s) or relative URL.")
            out = {
                'id': block_id,
                'type': 'scholarship_info',
                'title': title,
                'provider': _clean_text(block.get('provider', ''), f'blocks[{idx}].provider', max_len=140, allow_empty=True),
                'amount_or_benefit': _clean_text(block.get('amount_or_benefit', ''), f'blocks[{idx}].amount_or_benefit', max_len=160, allow_empty=True),
                'eligibility': _clean_text(block.get('eligibility', ''), f'blocks[{idx}].eligibility', max_len=400, allow_empty=True),
                'deadline': _clean_text(block.get('deadline', ''), f'blocks[{idx}].deadline', max_len=80, allow_empty=True),
                'application_url': app_url,
                'highlights': _clean_str_list(block.get('highlights'), f'blocks[{idx}].highlights', max_items=12, max_len=240),
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

        elif b_type == 'source_reference':
            claim_id = _clean_optional_pos_int(block.get('claim_id'), f'blocks[{idx}].claim_id')
            if claim_id is not None and valid_claim_ids is not None and claim_id not in valid_claim_ids:
                raise ValidationError(f"Block {idx} source_reference claim_id {claim_id} does not belong to this revision.")
            source_url = (block.get('source_url') or '').strip()
            if source_url and not is_safe_url(source_url, allow_relative=True):
                raise ValidationError(f"Block {idx} source_reference source_url must be a safe http(s) or relative URL.")
            out = {
                'id': block_id,
                'type': 'source_reference',
                'title': _clean_text(block.get('title', 'Source Citation'), f'blocks[{idx}].title', max_len=140, allow_empty=True),
                'claim_id': claim_id,
                'source_title': _clean_text(block.get('source_title', ''), f'blocks[{idx}].source_title', max_len=220, allow_empty=not strict),
                'publisher': _clean_text(block.get('publisher', ''), f'blocks[{idx}].publisher', max_len=140, allow_empty=True),
                'source_url': source_url,
                'accessed_at': _clean_text(str(block.get('accessed_at', '')), f'blocks[{idx}].accessed_at', max_len=32, allow_empty=True),
                'note': _clean_text(block.get('note', ''), f'blocks[{idx}].note', max_len=400, allow_empty=True),
            }
            if extra_meta is not None:
                out['extra'] = extra_meta
            normalized.append(out)

    return normalized


def validate_and_normalize_faqs(raw_faqs, *, strict: bool = True, valid_claim_ids: set[int] | None = None) -> list:
    if raw_faqs is None:
        return []
    if not isinstance(raw_faqs, list):
        raise ValidationError("faqs must be a JSON array.")
    if len(raw_faqs) > 50:
        raise ValidationError("faqs cannot exceed 50 items.")

    cleaned = []
    for idx, item in enumerate(raw_faqs):
        if not isinstance(item, dict):
            raise ValidationError(f"FAQ {idx} must be an object.")
        question = _clean_text(item.get('question', ''), f'faqs[{idx}].question', max_len=300, allow_empty=not strict)
        answer, ans_runs = _normalize_rich_or_plain_text(
            item,
            text_key='answer',
            runs_key='answer_runs',
            field_prefix=f'faqs[{idx}]',
            max_len=4000,
            allow_empty=not strict,
            valid_claim_ids=valid_claim_ids,
        )
        entry = {'question': question, 'answer': answer}
        if ans_runs is not None:
            entry['answer_runs'] = ans_runs
        cleaned.append(entry)
    return cleaned


def extract_links_from_blocks(blocks: list) -> list[str]:
    """Extract http(s) URLs across v1, v2, and v3 runs/blocks for SSRF-safe broken-link scanning."""
    urls = []
    seen = set()
    url_pattern = re.compile(r'https?://[^\s<>"\'\)]+')

    def _add(u: str):
        val = (u or '').strip().rstrip('.,;)')
        if val and val not in seen and val.startswith(('http://', 'https://')):
            seen.add(val)
            urls.append(val)

    def _scan_runs(runs):
        for r in runs or []:
            if not isinstance(r, dict):
                continue
            for m in r.get('marks') or []:
                if isinstance(m, dict) and m.get('type') == 'link':
                    href = (m.get('attrs') or {}).get('href') or ''
                    _add(href)

    def _scan_nodes(nodes):
        for n in nodes or []:
            if not isinstance(n, dict):
                continue
            _scan_runs(n.get('runs'))
            if isinstance(n.get('text'), str):
                for m in url_pattern.findall(n['text']):
                    _add(m)
            _scan_nodes(n.get('children'))

    for blk in blocks or []:
        if not isinstance(blk, dict):
            continue
        for key in ('url', 'source_url', 'button_url', 'official_url', 'application_url'):
            if isinstance(blk.get(key), str):
                _add(blk[key])
        for key in ('text', 'description'):
            if isinstance(blk.get(key), str):
                for m in url_pattern.findall(blk[key]):
                    _add(m)
        _scan_runs(blk.get('runs'))
        _scan_nodes(blk.get('nodes'))
        for r_list in blk.get('item_runs') or []:
            _scan_runs(r_list)
        for h_runs in blk.get('header_runs') or []:
            _scan_runs(h_runs)
        for r_row in blk.get('row_runs') or []:
            for c_runs in r_row or []:
                _scan_runs(c_runs)
        for item in blk.get('items') or []:
            if isinstance(item, str):
                for m in url_pattern.findall(item):
                    _add(m)
            elif isinstance(item, dict):
                if isinstance(item.get('url'), str):
                    _add(item['url'])
                if isinstance(item.get('answer'), str):
                    for m in url_pattern.findall(item['answer']):
                        _add(m)
                _scan_runs(item.get('answer_runs'))
    return urls


def convert_legacy_sections_to_blocks(content_sections: list) -> list:
    """
    Convert legacy guides.js `contentSections` ({id, heading, content HTML})
    into deterministic structured CMS blocks without losing text or structure.
    """
    blocks = []
    used_anchors = set()

    for section in content_sections or []:
        heading = (section.get('heading') or '').strip()
        sec_id = (section.get('id') or '').strip()
        if heading:
            anchor = _ensure_unique_anchor(heading, used_anchors, sec_id)
            blocks.append({
                'id': f"sec-{anchor}",
                'type': 'section_heading',
                'level': 2,
                'text': heading,
                'anchor': anchor,
            })

        html = section.get('content') or ''
        soup = BeautifulSoup(html, 'html.parser')
        for node in soup.find_all(['p', 'ul', 'ol', 'h3']):
            if node.name == 'h3':
                text = node.get_text(' ', strip=True)
                if text:
                    anchor = _ensure_unique_anchor(text, used_anchors)
                    blocks.append({
                        'id': f"blk-{uuid.uuid4().hex[:10]}",
                        'type': 'section_heading',
                        'level': 3,
                        'text': text,
                        'anchor': anchor,
                    })
            elif node.name == 'p':
                strong = node.find('strong')
                full_text = node.get_text(' ', strip=True)
                if not full_text:
                    continue
                if strong and full_text.startswith(strong.get_text(strip=True)):
                    lead = strong.get_text(' ', strip=True)
                    rest = full_text[len(lead):].strip()
                    item = {'id': f"blk-{uuid.uuid4().hex[:10]}", 'type': 'paragraph', 'text': rest or lead}
                    if rest:
                        item['lead'] = lead
                    blocks.append(item)
                else:
                    blocks.append({'id': f"blk-{uuid.uuid4().hex[:10]}", 'type': 'paragraph', 'text': full_text})
            elif node.name in ('ul', 'ol'):
                items = [li.get_text(' ', strip=True) for li in node.find_all('li') if li.get_text(strip=True)]
                if items:
                    blocks.append({
                        'id': f"blk-{uuid.uuid4().hex[:10]}",
                        'type': 'list',
                        'style': 'ordered' if node.name == 'ol' else 'bullet',
                        'items': items,
                    })

        if not soup.find_all(['p', 'ul', 'ol', 'h3']):
            plain = soup.get_text(' ', strip=True)
            if plain:
                blocks.append({'id': f"blk-{uuid.uuid4().hex[:10]}", 'type': 'paragraph', 'text': plain})

    return blocks
