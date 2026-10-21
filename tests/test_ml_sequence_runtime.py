"""Actual ONNX execution and fail-closed portable input contracts."""
import base64
import hashlib
import numpy as np
import pytest
from ati_shared_sdk.common.ml_model_runtime import MlModelRuntimeError
from ati_shared_sdk.common.ml_sequence_runtime import (normalize_sequence_windows, score_sequence_model,
    sequence_model_logits, sequence_probabilities, ml_kernel_identity)


def descriptor():
    onnx=pytest.importorskip('onnx')
    pytest.importorskip('onnxruntime')
    from onnx import helper,TensorProto
    graph=helper.make_graph([helper.make_node('ReduceMean',['sequence'],['score'],axes=[1,2],keepdims=0)],
        'real-mean-logit',[helper.make_tensor_value_info('sequence',TensorProto.FLOAT,['batch',2,1])],
        [helper.make_tensor_value_info('score',TensorProto.FLOAT,['batch'])])
    model=helper.make_model(graph,opset_imports=[helper.make_opsetid('',17)],ir_version=9)
    onnx.checker.check_model(model,full_check=True)
    content=model.SerializeToString()
    return {'format':'ONNX','pickleAllowed':False,'contentBase64':base64.b64encode(content).decode(),
        'contentHash':hashlib.sha256(content).hexdigest(),
        'inputContract':{'featureNames':['x'],'sequenceLength':2,'tensorLayout':'BATCH_TIME_FEATURE',
            'normalization':{'mean':[2.0],'scale':[2.0]}}}


def test_real_onnx_scales_once_preserves_raw_logits_and_batch_order():
    model=descriptor()
    values=np.asarray([[[2.],[6.]],[[0.],[0.]]],np.float32)
    np.testing.assert_array_equal(sequence_model_logits(model,values,feature_names=['x']),[1.,-1.])
    np.testing.assert_allclose(score_sequence_model(model,values,feature_names=['x']),[.7310586,.2689414],atol=1e-7)
    assert ml_kernel_identity()['owner']=='ati-shared-sdk'
    assert len(ml_kernel_identity()['sourceDigest'])==64


@pytest.mark.parametrize('mutation,code',[
    (lambda m:m.update(contentHash='0'*64),'content_hash_mismatch'),
    (lambda m:m['inputContract']['normalization'].update(scale=[0]),'normalization_invalid'),
    (lambda m:m['inputContract'].update(featureNames=['other']),'input_contract_invalid'),
    (lambda m:m.update(pickleAllowed=True),'safe_format_required')])
def test_real_portable_model_rejects_tamper_and_wrong_feature_order(mutation,code):
    model=descriptor();mutation(model)
    with pytest.raises(MlModelRuntimeError,match=code):
        score_sequence_model(model,[[[2.],[6.]]],feature_names=['x'])


def test_nonfinite_and_malformed_windows_are_rejected_before_runtime_load():
    contract={'featureNames':['x'],'sequenceLength':2,'tensorLayout':'BATCH_TIME_FEATURE','normalization':{'mean':[0.],'scale':[1.]}}
    for values in ([[[float('nan')],[1.]]],[[[float('inf')],[1.]]],[[1.],[2.]]):
        with pytest.raises(MlModelRuntimeError,match='tensor_invalid'):
            normalize_sequence_windows(contract,values,feature_names=['x'])
    np.testing.assert_array_equal(sequence_probabilities([-10000.,10000.]),[0.,1.])
