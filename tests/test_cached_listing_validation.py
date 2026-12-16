from copy import deepcopy
from hashlib import sha256
import unittest

from outreach_agent.report_quality import _corroborated_target

TARGET = "https://owl.example.org/"
SITE = "https://town.example.org/inn/owl"
ADDRESS = "25 Lake Ave, South Town, Maine, 12345"
ADDRESS_WITNESS = "25 Lake Avenue, South Town, ME 12345"
QUOTE = "Address: " + ADDRESS_WITNESS
KEY = "outreach-entity-proof:" + "b"*32
STAMP = "2026-10-12T01:03:12+00:00"
IDENTITY = dict(business_name="Owl House", address=ADDRESS, location="South Town, ME")
ROW = dict(title="Owl House Bed & Breakfast | Visit Town", is_target=False, source_id="s4", url=SITE)
SEARCH = dict(query_id="q",provider_request_id="r",source_id="s",measured_at=STAMP,results=[ROW])
ENTRY = dict(name="Owl House",evidence_ids=["a"],identity_resolution=dict(
    basis="CORROBORATED_THIRD_PARTY_ENTITY",evidence_ids=[KEY]))
EVIDENCE = dict(verification="CACHED_EXA_EXACT_LISTING_NAME_FULL_ADDRESS_LOCALITY",id=KEY,
    source_observation_id="o",citation_id="a",observed_name="Owl House",observed_address=ADDRESS,
    observed_locality="South Town",address_evidence=ADDRESS_WITNESS,name_evidence="Owl House | Town",
    captured_at=STAMP,url=SITE+"/",content_sha256="a"*64,content_scope="EXA_CONTENTS_CACHE_ONLY",
    exa_request_id="r",exa_result_id="s4",exa_observation_id="s",contents_request_id="c",
    snapshot_record_id="outreach-entity-snapshot:"+"b"*32,excerpt=QUOTE,excerpt_sha256=sha256(QUOTE.encode()).hexdigest())


class ListingTests(unittest.TestCase):
    def validate(self, proof=EVIDENCE, search=SEARCH):
        obs = dict(query_id="q",source_id="o",citation_evidence=[dict(id="a",url=SITE)],identity_evidence=[proof])
        return _corroborated_target(obs, ENTRY, {SITE}, IDENTITY, TARGET, search)

    def test_dated_corroboration_only(self):
        self.assertTrue(self.validate())
        self.assertFalse(self.validate(search=dict(SEARCH,query_id="unrelated")))
        self.assertFalse(self.validate(search=dict(SEARCH,results=[dict(ROW,url=SITE+"2")])))
        self.assertFalse(self.validate(search=dict(SEARCH,results=[dict(ROW,title="Local inns")])))
        self.assertFalse(self.validate(search=dict(SEARCH,results=[ROW,ROW])))

    def test_drift_rejected(self):
        for key,value in (("contents_request_id",""),("content_scope","live"),("excerpt","bad"),
                          ("name_evidence","Owl House neighbor"),("observed_address","25 Lake Ave"),
                          ("address_evidence","25 Lake Avenue, South Town, ME"),("exa_result_id","other"),
                          ("citation_id","other"),("snapshot_record_id","other")):
            self.assertFalse(self.validate(dict(EVIDENCE,**{key:value})),key)
