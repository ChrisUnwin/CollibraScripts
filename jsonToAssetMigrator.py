"""
===============================================================================
COLLIBRA JSON-TO-ASSET MIGRATOR
===============================================================================
AUTHORS: chris.unwin@collibra.com | Google Gemini Pro
STATUS:  Community Project (Not officially supported by Collibra)
WARNING: Use with caution. Always test in a non-production environment first.
This script creates and modifies data in the target instance.

DESCRIPTION:
This script reads the JSON output from the Extractor and recreates the hierarchy
and data in a target Collibra instance. It features a "Platinum" migration engine
that handles:
  - Smart Type Matching: Matches types by Global ID, Local ID, Exact Name, or Fuzzy Name.
  - Identity Verification: Prevents asset "absorption" by ensuring names match exactly.
  - Nuclear Deduplication: Aggressively checks for existing attributes to prevent duplicates.
  - Dynamic Resolution: Automatically maps OOTB and Custom relations without manual config.

CHANGELOG:
- v1-v5:  Basic migration logic with diagnostic logging for missing types.
- v6-v10: Added verbose logging, manual mapping options, and smart token matching.
- v11-v13: Introduced OOTB relation fallback and "nuclear" attribute deduplication.
- v14:    Added Asset Identity Validation to prevent merging distinct assets.
- v15:    (Current) Full Visibility Mode. Detailed logging for every creation event 
(Assets, Attributes, Relations) to ensure total transparency.
===============================================================================
"""

import json
import logging
import os
import sys
import base64
import requests
import re
from datetime import datetime

# =================== CONFIGURATION ===================

TARGET_URL = "https://your-environment.collibra.com/" 
TARGET_USERNAME = "Username"
TARGET_PASSWORD = "Password"
TARGET_ROOT_COMMUNITY_ID = "your-root-community" 

# SOURCE FILES (UPDATE THESE!)
FILE_COMMUNITIES = "source_communities_20260102_120054.json"
FILE_DOMAINS = "source_domains_20260102_120054.json"
FILE_ASSETS = "source_assets_20260102_120054.json"
FILE_TYPES = "source_type_metadata_20260102_120054.json"

LOG_DIR = "migration_logs"
VERBOSE_LOGGING = True

# =================== SETUP & UTILS ===================

if not os.path.exists(LOG_DIR): os.makedirs(LOG_DIR)
timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
log_file = os.path.join(LOG_DIR, f"migration_v15_{timestamp}.log")

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(log_file, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

ID_MAP = {} # Source ID -> Target ID
ASSET_NAME_MAP = {} # Target ID -> Asset Name (For better logging)
TARGET_CACHE = {'assetTypes': [], 'attributeTypes': [], 'domainTypes': [], 'relationTypes': []}

def create_session():
    s = requests.Session()
    credentials = f"{TARGET_USERNAME}:{TARGET_PASSWORD}"
    encoded = base64.b64encode(credentials.encode()).decode()
    s.headers.update({'Authorization': f'Basic {encoded}', 'Content-Type': 'application/json'})
    s.base_url = TARGET_URL.rstrip('/')
    return s

def load_json(filename):
    try:
        # Auto-detect folder path if file isn't in root
        if not os.path.exists(filename):
            potential = os.path.join(os.getcwd(), "collibra_extraction_v4_20260102_120054", filename)
            if os.path.exists(potential): filename = potential
            
        if not os.path.exists(filename):
            logger.error(f"File not found: {filename}")
            sys.exit(1)
        with open(filename, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception as e:
        logger.error(f"Failed to load {filename}: {str(e)}")
        sys.exit(1)

def normalize_text(text):
    if not text: return ""
    s = str(text)
    s = re.sub(r'<[^>]+>', '', s) 
    s = re.sub(r'[^a-zA-Z0-9\s]', '', s) 
    return " ".join(s.lower().split())

def fetch_all_target_types(session):
    endpoints = {'assetTypes': 'assetTypes', 'attributeTypes': 'attributeTypes', 'relationTypes': 'relationTypes', 'domainTypes': 'domainTypes'}
    for key, endpoint in endpoints.items():
        results = []
        offset = 0
        while True:
            try:
                resp = session.get(f"{session.base_url}/rest/2.0/{endpoint}", params={'offset': offset, 'limit': 1000})
                data = resp.json().get('results', [])
                results.extend(data)
                if len(data) < 1000: break
                offset += 1000
            except: break
        
        if key == 'relationTypes':
            TARGET_CACHE[key] = results 
        else:
            TARGET_CACHE[key] = {t['name'].lower(): t['id'] for t in results}
            for t in results: TARGET_CACHE[key][t['id']] = t['id']

def find_relation_type_id(source_id, source_name, source_resource_id=None):
    target_rels = TARGET_CACHE['relationTypes']
    if source_resource_id:
        for t in target_rels:
            if t.get('resourceId') == source_resource_id: return t['id']
    for t in target_rels:
        if t['id'] == source_id: return t['id']
    if not source_name: return None

    src_clean = normalize_text(source_name)
    src_tokens = set(src_clean.split())
    best_match = None
    best_score = 0.0

    for t in target_rels:
        r = t.get('role', '')
        c = t.get('coRole', '')
        fwd = f"{r} {c}"
        rev = f"{c} {r}"
        
        if normalize_text(fwd) == src_clean: return t['id']
        if normalize_text(rev) == src_clean: return t['id']

        tgt_tokens = set(normalize_text(fwd).split())
        if not src_tokens or not tgt_tokens: continue
        overlap = len(src_tokens.intersection(tgt_tokens))
        union = len(src_tokens.union(tgt_tokens))
        score = overlap / union if union > 0 else 0
        if score > best_score:
            best_score = score
            best_match = t['id']

    if best_match and best_score >= 0.8: return best_match
    return None

def resolve_standard_type(category, source_id, source_name):
    cache = TARGET_CACHE.get(category, {})
    if source_id in cache: return cache[source_id]
    if source_name and source_name.lower() in cache: return cache[source_name.lower()]
    return None

# =================== MIGRATION LOGIC ===================

def migrate_communities(session, source_communities):
    logger.info("--- Migrating Communities ---")
    source_ids = {c['id'] for c in source_communities}
    source_root = None
    children_map = {}
    for c in source_communities:
        pid = c.get('parent', {}).get('id')
        if not pid or pid not in source_ids: source_root = c
        else:
            if pid not in children_map: children_map[pid] = []
            children_map[pid].append(c)

    if not source_root: return
    ID_MAP[source_root['id']] = TARGET_ROOT_COMMUNITY_ID
    
    queue = children_map.get(source_root['id'], [])
    while queue:
        current = queue.pop(0)
        source_id = current['id']
        target_parent_id = ID_MAP.get(current['parent']['id'])
        if not target_parent_id: continue

        resp = session.get(f"{session.base_url}/rest/2.0/communities", params={'parentId': target_parent_id, 'name': current['name'], 'exactMatch': True})
        if resp.status_code == 200 and resp.json()['total'] > 0:
            target_id = resp.json()['results'][0]['id']
            ID_MAP[source_id] = target_id
            if VERBOSE_LOGGING: logger.info(f"  [FOUND] Community: '{current['name']}' ({target_id})")
        else:
            payload = {'parentId': target_parent_id, 'name': current['name'], 'description': current.get('description', '')}
            create_resp = session.post(f"{session.base_url}/rest/2.0/communities", json=payload)
            if create_resp.status_code == 201: 
                target_id = create_resp.json()['id']
                ID_MAP[source_id] = target_id
                if VERBOSE_LOGGING: logger.info(f"  [CREATED] Community: '{current['name']}' ({target_id})")
        
        if source_id in children_map: queue.extend(children_map[source_id])

def migrate_domains(session, source_domains):
    logger.info("--- Migrating Domains ---")
    for domain in source_domains:
        source_id = domain['id']
        target_comm_id = ID_MAP.get(domain.get('community', {}).get('id'))
        if not target_comm_id: continue

        resp = session.get(f"{session.base_url}/rest/2.0/domains", params={'communityId': target_comm_id, 'name': domain['name'], 'exactMatch': True})
        if resp.status_code == 200 and resp.json()['total'] > 0:
             target_id = resp.json()['results'][0]['id']
             ID_MAP[source_id] = target_id
             if VERBOSE_LOGGING: logger.info(f"  [FOUND] Domain: '{domain['name']}' ({target_id})")
        else:
            t_id = resolve_standard_type('domainTypes', domain.get('type', {}).get('id'), domain.get('type', {}).get('name'))
            if not t_id: continue
            payload = {'communityId': target_comm_id, 'name': domain['name'], 'typeId': t_id, 'description': domain.get('description', '')}
            create_resp = session.post(f"{session.base_url}/rest/2.0/domains", json=payload)
            if create_resp.status_code == 201: 
                target_id = create_resp.json()['id']
                ID_MAP[source_id] = target_id
                if VERBOSE_LOGGING: logger.info(f"  [CREATED] Domain: '{domain['name']}' ({target_id})")

def migrate_assets(session, source_assets):
    logger.info("--- Migrating Assets ---")
    count = 0
    for asset in source_assets:
        source_id = asset['id']
        target_domain_id = ID_MAP.get(asset.get('domain', {}).get('id'))
        if source_id in ID_MAP or not target_domain_id: continue

        t_id = resolve_standard_type('assetTypes', asset.get('type', {}).get('id'), asset.get('type', {}).get('name'))
        if not t_id: continue

        # 1. Search for existing
        found_id = None
        resp = session.get(f"{session.base_url}/rest/2.0/assets", params={'domainId': target_domain_id, 'name': asset['name'], 'exactMatch': True})
        
        if resp.status_code == 200 and resp.json()['total'] > 0:
            candidate = resp.json()['results'][0]
            # IDENTITY CHECK
            if candidate['name'] == asset['name']:
                found_id = candidate['id']
                if VERBOSE_LOGGING: logger.info(f"  [FOUND] Asset: '{asset['name']}' ({found_id})")
            else:
                if VERBOSE_LOGGING: logger.warning(f"  [MISMATCH] Found '{candidate['name']}' but wanted '{asset['name']}'. Creating new.")

        # 2. Map or Create
        if found_id:
            ID_MAP[source_id] = found_id
            ASSET_NAME_MAP[found_id] = asset['name']
        else:
            payload = {'domainId': target_domain_id, 'name': asset['name'], 'displayName': asset.get('displayName'), 'typeId': t_id}
            create_resp = session.post(f"{session.base_url}/rest/2.0/assets", json=payload)
            if create_resp.status_code == 201: 
                new_id = create_resp.json()['id']
                ID_MAP[source_id] = new_id
                ASSET_NAME_MAP[new_id] = asset['name']
                count += 1
                if VERBOSE_LOGGING: logger.info(f"  [CREATED] Asset: '{asset['name']}' ({new_id})")
            else:
                if VERBOSE_LOGGING: logger.error(f"  [FAIL] Could not create Asset '{asset['name']}': {create_resp.text}")

    logger.info(f"Total Assets Created/Mapped: {len(ID_MAP)}")

def check_attribute_exists(session, asset_id, type_id, clean_value):
    try:
        resp = session.get(f"{session.base_url}/rest/2.0/attributes", params={'assetId': asset_id})
        for attr in resp.json().get('results', []):
            existing_tid = attr.get('type', {}).get('id')
            existing_val = normalize_text(attr.get('value', ''))
            if existing_tid == type_id and existing_val == clean_value: return True
    except: pass
    return False

def migrate_attributes(session, source_assets):
    logger.info("--- Migrating Attributes ---")
    success = 0
    skipped = 0
    for asset in source_assets:
        target_asset_id = ID_MAP.get(asset['id'])
        if not target_asset_id: continue
        
        asset_name = ASSET_NAME_MAP.get(target_asset_id, "Unknown Asset")

        for attr in asset.get('attributes', []):
            raw_val = attr.get('value')
            if not raw_val: continue
            clean_val = normalize_text(raw_val)
            
            type_name = attr.get('type', {}).get('name')
            t_id = resolve_standard_type('attributeTypes', attr.get('type', {}).get('id'), type_name)
            if not t_id: continue

            if check_attribute_exists(session, target_asset_id, t_id, clean_val):
                skipped += 1
                if VERBOSE_LOGGING: logger.info(f"  [SKIP] Duplicate '{type_name}' for Asset '{asset_name}'")
                continue

            payload = {'assetId': target_asset_id, 'typeId': t_id, 'value': raw_val}
            resp = session.post(f"{session.base_url}/rest/2.0/attributes", json=payload)
            if resp.status_code == 201: 
                success += 1
                if VERBOSE_LOGGING: logger.info(f"  [CREATED] Attribute '{type_name}' for Asset '{asset_name}'")

    logger.info(f"Attributes: {success} created, {skipped} skipped.")

def migrate_relations(session, source_assets):
    logger.info("--- Migrating Relations ---")
    stats = {'created': 0, 'skipped_sys': 0, 'failed': 0}

    for asset in source_assets:
        target_head_id = ID_MAP.get(asset['id'])
        if not target_head_id: continue
        
        asset_name = ASSET_NAME_MAP.get(target_head_id, "Unknown Asset")

        for rel in asset.get('relations', []):
            src_type_id = rel.get('type', {}).get('id')
            src_res_id = rel.get('type', {}).get('resourceId')
            src_type_name = rel.get('type', {}).get('name')
            
            if src_type_id == "00000000-0000-0000-0000-000000007000":
                stats['skipped_sys'] += 1
                continue

            target_type_id = find_relation_type_id(src_type_id, src_type_name, src_res_id)
            if not target_type_id:
                if VERBOSE_LOGGING: logger.warning(f"  [FAIL] Missing Type '{src_type_name}' for Asset '{asset_name}'")
                stats['failed'] += 1
                continue

            src_id_source = rel.get('source', {}).get('id')
            tgt_id_source = rel.get('target', {}).get('id')
            target_src_id = ID_MAP.get(src_id_source)
            target_tgt_id = ID_MAP.get(tgt_id_source)

            if target_src_id and target_tgt_id:
                payload = {'sourceId': target_src_id, 'targetId': target_tgt_id, 'typeId': target_type_id}
                resp = session.post(f"{session.base_url}/rest/2.0/relations", json=payload)
                if resp.status_code == 201: 
                    stats['created'] += 1
                    if VERBOSE_LOGGING: logger.info(f"  [CREATED] Relation '{src_type_name}' for Asset '{asset_name}'")

    logger.info(f"Relations: {stats['created']} created, {stats['failed']} failed.")

if __name__ == "__main__":
    logger.info("=== STARTING MIGRATION V15 (FULL VISIBILITY) ===")
    
    communities_data = load_json(FILE_COMMUNITIES)
    domains_data = load_json(FILE_DOMAINS)
    assets_data = load_json(FILE_ASSETS)
    types_data = load_json(FILE_TYPES) 

    session = create_session()
    fetch_all_target_types(session)

    migrate_communities(session, communities_data)
    migrate_domains(session, domains_data)
    migrate_assets(session, assets_data)
    migrate_attributes(session, assets_data)
    migrate_relations(session, assets_data)

    logger.info("=== MIGRATION COMPLETED ===")
    logger.info(f"Check logs in {LOG_DIR}")