from dataclasses import replace
from decimal import Decimal as D
import json
import hashlib
import pytest
from app.t100_v40_incident_recovery_evidence import canonical_evidence,OID,SYMBOL
from app.t100_live_durable_recovery import PositionCheckpoint
from app.t100_live_fill_ledger import VerifiedFill,VerifiedOrderFillSet

def fixture():
    cp=PositionCheckpoint(SYMBOL,OID,"100","10",D("125"),D(".9875"),
                          "99",D("1.7364"),D("0"),False,"OPEN",1)
    f=VerifiedFill("101","100","10","OPEN_SHORT",D("125"),D(".9875"),D(".0098"),1801000,1)
    fs=VerifiedOrderFillSet("100","10",SYMBOL,"OPEN_SHORT",3,D("125"),D(".9875"),
                            "USDT",(f,),"a"*64,True,True)
    return cp,fs

def test_evidence_digest_deterministic_and_explicitly_non_authorizing():
    cp,fs=fixture()
    args=dict(checkpoint=cp,fill=fs,provenance="MARKET_OPERATOR_CONFIRMED_API_OMITTED")
    digest,payload=canonical_evidence(**args)
    assert (digest,payload)==canonical_evidence(**args)
    assert digest==hashlib.sha256(payload.encode()).hexdigest()
    row=json.loads(payload)
    assert row["managed_checkpoint_persisted"] is False
    assert row["live_authorization"] is False
    assert row["provenance"]==args["provenance"]
    assert row["checkpoint_candidate"]["contracts"]=="125"
    assert row["verified_entry_fill"]["fills"][0]["timestamp_ms"]==1801000

def test_reject_unverified_or_mismatched_candidate():
    cp,fs=fixture()
    for c,f,p in ((replace(cp,contracts=D("124")),fs,"MARKET_API_VERIFIED"),
                  (cp,replace(fs,position_id="11"),"MARKET_API_VERIFIED"),
                  (cp,fs,"UNVERIFIED"),
                  (cp,replace(fs,final_order_fill_history_complete=False),"MARKET_API_VERIFIED")):
        with pytest.raises(ValueError,match="INCIDENT_EVIDENCE_IDENTITY_INVALID"):
            canonical_evidence(checkpoint=c,fill=f,provenance=p)
