import pytest
from unittest.mock import AsyncMock
from types import SimpleNamespace
from app.t100_v40_order_history_shape_diagnostic import summarize, _inspect, HistoryShapeGetOnly, PATH

def test_structure_only():
    rows=[{"orderId":"private-order","positionId":"private-position","price":"private-price"}]
    a=summarize(rows,page=1)
    assert a["shape"]=="ARRAY" and a["row_count"]==1 and not a["metadata_consistent"]
    assert "private" not in repr(a)
    b=summarize({"resultList":rows,"pageSize":2,"totalCount":1,"totalPage":1,"currentPage":1},page=1)
    assert b["metadata_consistent"] and b["shape"]=="OBJECT_WITH_RESULT_LIST"
    assert not summarize({"resultList":rows,"pageSize":2,"totalCount":3,"totalPage":2,"currentPage":1},page=1)["metadata_consistent"]

@pytest.mark.asyncio
async def test_empty_samples_scoped_get_only():
    probe=SimpleNamespace(_private_get=AsyncMock(return_value=[]))
    rows=await _inspect(probe,end_ms=1798000000000)
    assert len(rows)==3 and all(x["shape"]=="ARRAY" for x in rows)
    assert probe._private_get.await_count==3
    for call in probe._private_get.await_args_list:
        assert call.args[0]==PATH
        assert call.args[1]["states"]=="1,2,3,4,5"
        assert call.args[1]["page_size"]==2
    assert HistoryShapeGetOnly._allowed(PATH)
    assert not HistoryShapeGetOnly._allowed("/api/v1/private/order/create")
    assert not hasattr(HistoryShapeGetOnly,"_private_post")

@pytest.mark.asyncio
async def test_nonempty_samples_compare_pages_without_ids():
    first=[{"orderId":"100","positionId":"10"}]
    second=[{"orderId":"101","positionId":"10"}]
    probe=SimpleNamespace(_private_get=AsyncMock(side_effect=[first,second,first,[],[]]))
    result=await _inspect(probe,end_ms=1798000000000)
    assert result[0]["page_one_stable"] and result[0]["page_order_ids_disjoint"]
    assert "100" not in repr(result)
