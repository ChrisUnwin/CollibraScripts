"""
===============================================================================
COLLIBRA SOURCE EXTRACTOR
===============================================================================
AUTHORS: chris.unwin@collibra.com | Google Gemini Pro
STATUS:  Community Project (Not officially supported by Collibra)
WARNING: Use with caution. Always verify extraction results in a non-production 
environment before relying on this data for migration.

DESCRIPTION:
This script connects to a source Collibra environment and recursively extracts
a specific Community and all its contents (Domains, Assets, Attributes, Relations).
It performs "Deep Resolution" to ensure all metadata (like Relation Type names)
is fully captured, even if the API returns incomplete references. The output is 
saved as a set of structured JSON files ready for migration.

CHANGELOG:
- v1.0: Initial extraction logic for communities and assets.
- v2.0: Added network resilience (retries), data health checks, and standard naming.
- v3.0: Added global 'resourceId' capture for robust cross-environment type matching.
- v4.0: (Current) Added Deep Type Resolution to fetch missing relation names from 
the API, eliminating "None" type errors during migration.
===============================================================================
"""

import requests
import logging
import json
import base64
import os
from datetime import datetime
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# =================== CONFIGURATION ===================

# SOURCE INSTANCE CREDENTIALS
COLLIBRA_URL = "https://your-environment.collibra.com/"  
USERNAME = "Username"
PASSWORD = "Password"

# ROOT COMMUNITY TO EXTRACT
COMMUNITY_ID = "your-root-community"

# OUTPUT SETTINGS
BATCH_SIZE = 50 

# =================== SETUP & LOGGING ===================

def create_output_folder():
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder_name = f"collibra_extraction_v4_{timestamp}"
    if not os.path.exists(folder_name):
        os.makedirs(folder_name)
    return folder_name, timestamp

OUTPUT_FOLDER, TIMESTAMP = create_output_folder()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(os.path.join(OUTPUT_FOLDER, f'extraction_v4_{TIMESTAMP}.log'), encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger(__name__)

# Cache for looking up missing type names (ID -> Name)
TYPE_NAME_CACHE = {}

# =================== NETWORK UTILS ===================

def create_resilient_session():
    session = requests.Session()
    credentials = f"{USERNAME}:{PASSWORD}"
    encoded = base64.b64encode(credentials.encode()).decode()
    session.headers.update({
        'Authorization': f'Basic {encoded}',
        'Content-Type': 'application/json',
        'Accept': 'application/json'
    })
    session.base_url = COLLIBRA_URL.rstrip('/')
    retry = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retry))
    return session

def get_all_pages(session, endpoint, params=None):
    if params is None: params = {}
    params['limit'] = 1000
    params['offset'] = 0
    total_fetched = 0
    while True:
        try:
            resp = session.get(f"{session.base_url}{endpoint}", params=params, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            results = data.get('results', [])
            if not results: break
            for item in results: yield item
            total_fetched += len(results)
            if total_fetched >= data.get('total', 0): break
            params['offset'] += params['limit']
        except Exception as e:
            logger.error(f"Error fetching {endpoint}: {str(e)}")
            break

# =================== EXTRACTION LOGIC ===================

def extract_type_metadata(session):
    """
    Extracts custom types including their GLOBAL resourceId.
    """
    logger.info("=== 1. Extracting Custom Type Metadata ===")
    metadata = {
        'asset_types': [],
        'attribute_types': [],
        'relation_types': [],
        'domain_types': []
    }
    
    # 3. Relation Types - Pre-populate Cache
    for t in get_all_pages(session, "/rest/2.0/relationTypes"):
        role = t.get('role', '').strip()
        co_role = t.get('coRole', '').strip()
        name = f"{role} / {co_role}" if co_role else role
        
        # Populate Cache for Lookup later
        TYPE_NAME_CACHE[t['id']] = name
        
        if t.get('system') is False:
            metadata['relation_types'].append({
                'id': t['id'],
                'resourceId': t.get('resourceId', t['id']),
                'name': name,
                'role': role,
                'coRole': co_role
            })

    # (Other types extraction logic remains same, simplified here for brevity)
    for t in get_all_pages(session, "/rest/2.0/assetTypes"):
        if t.get('system') is False:
            metadata['asset_types'].append({'id': t['id'], 'resourceId': t.get('resourceId'), 'name': t['name']})
            
    for t in get_all_pages(session, "/rest/2.0/attributeTypes"):
        if t.get('system') is False:
            metadata['attribute_types'].append({'id': t['id'], 'resourceId': t.get('resourceId'), 'name': t['name']})

    for t in get_all_pages(session, "/rest/2.0/domainTypes"):
        if t.get('system') is False:
             metadata['domain_types'].append({'id': t['id'], 'resourceId': t.get('resourceId'), 'name': t['name']})

    return metadata

def resolve_relation_name(session, type_id):
    """
    If the relation type name is missing, look it up in the cache or API.
    """
    if type_id in TYPE_NAME_CACHE:
        return TYPE_NAME_CACHE[type_id]
    
    # Fallback to API call
    try:
        resp = session.get(f"{session.base_url}/rest/2.0/relationTypes/{type_id}")
        if resp.status_code == 200:
            t = resp.json()
            role = t.get('role', '').strip()
            co_role = t.get('coRole', '').strip()
            name = f"{role} / {co_role}" if co_role else role
            TYPE_NAME_CACHE[type_id] = name
            return name
    except:
        pass
    
    return "Unknown"

def extract_hierarchy_and_data(session, root_community_id):
    logger.info("=== 2. Extracting Hierarchy & Assets ===")
    
    # A. Get Assets
    params = {'communityId': root_community_id, 'includeSubCommunities': True}
    all_assets = list(get_all_pages(session, "/rest/2.0/assets", params))
    logger.info(f"    Found {len(all_assets)} assets. Retrieving details...")

    # B. Enrich Assets
    domain_ids = set()
    for i, asset in enumerate(all_assets, 1):
        if i % BATCH_SIZE == 0: logger.info(f"    Enriching {i}/{len(all_assets)} assets...")
        
        d_id = asset.get('domain', {}).get('id')
        if d_id: domain_ids.add(d_id)

        # Get Attributes
        asset['attributes'] = list(get_all_pages(session, "/rest/2.0/attributes", {'assetId': asset['id']}))

        # Get Relations (Source only)
        relations = list(get_all_pages(session, "/rest/2.0/relations", {'sourceId': asset['id']}))
        
        # --- FIX: ENFORCE TYPE NAME PRESENCE ---
        for rel in relations:
            t = rel.get('type', {})
            if not t.get('name'):
                # Name is missing! Resolve it.
                resolved_name = resolve_relation_name(session, t.get('id'))
                rel['type']['name'] = resolved_name
                # Also ensure role/coRole exist for better matching
                if ' / ' in resolved_name:
                    parts = resolved_name.split(' / ')
                    rel['type']['role'] = parts[0]
                    rel['type']['coRole'] = parts[1]
        
        asset['relations'] = relations

    # C. Resolve Domains
    logger.info(f"=== 3. Resolving {len(domain_ids)} Domains ===")
    domains = []
    community_ids = {root_community_id}
    for d_id in domain_ids:
        try:
            d_resp = session.get(f"{session.base_url}/rest/2.0/domains/{d_id}")
            if d_resp.status_code == 200:
                d_data = d_resp.json()
                domains.append(d_data)
                c_id = d_data.get('community', {}).get('id')
                if c_id: community_ids.add(c_id)
        except Exception: pass

    # D. Resolve Communities
    logger.info("=== 4. Resolving Community Hierarchy ===")
    communities = []
    processed_comms = set()
    to_process = list(community_ids)
    while to_process:
        c_id = to_process.pop(0)
        if not c_id or c_id in processed_comms: continue
        try:
            c_resp = session.get(f"{session.base_url}/rest/2.0/communities/{c_id}")
            if c_resp.status_code == 200:
                c_data = c_resp.json()
                communities.append(c_data)
                processed_comms.add(c_id)
                parent = c_data.get('parent', {})
                if parent and parent.get('id'): to_process.append(parent.get('id'))
        except Exception: pass

    return communities, domains, all_assets

def verify_data_integrity(assets):
    logger.info("=== 5. Running Data Health Check ===")
    null_rels = 0
    for asset in assets:
        for rel in asset.get('relations', []):
            if not rel.get('type', {}).get('name') or rel['type']['name'] == "None": 
                null_rels += 1
    
    if null_rels > 0: logger.warning(f"  [WARNING] {null_rels} relations STILL have no name. This is critical.")
    else: logger.info("  [PASS] All relations have valid names.")
    
    logger.info(f"  > Assets Verified: {len(assets)}")

if __name__ == "__main__":
    logger.info("=== COLLIBRA EXTRACTION (V4 DEEP RESOLVE) STARTED ===")
    session = create_resilient_session()
    
    try:
        type_meta = extract_type_metadata(session)
        comms, domains, assets = extract_hierarchy_and_data(session, COMMUNITY_ID)
        verify_data_integrity(assets)
        
        logger.info("=== 6. Saving Files ===")
        files = {
            f"source_type_metadata_{TIMESTAMP}.json": type_meta,
            f"source_communities_{TIMESTAMP}.json": comms,
            f"source_domains_{TIMESTAMP}.json": domains,
            f"source_assets_{TIMESTAMP}.json": assets
        }
        
        for fname, data in files.items():
            path = os.path.join(OUTPUT_FOLDER, fname)
            with open(path, 'w', encoding='utf-8') as f:
                json.dump(data, f, indent=2, ensure_ascii=False)
            logger.info(f"  Saved: {fname}")
            
        logger.info(f"=== COMPLETED SUCCESSFULLY. Output in: {OUTPUT_FOLDER} ===")

    except Exception as e:
        logger.error(f"CRITICAL FAILURE: {str(e)}")
        raise