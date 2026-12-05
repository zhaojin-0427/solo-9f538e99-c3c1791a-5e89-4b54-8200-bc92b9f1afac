"""Request/response models for the claim desk API."""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, Field, StringConstraints

FeatureKey = Annotated[str, StringConstraints(min_length=1, max_length=40)]
FeatureValue = Annotated[str, StringConstraints(min_length=1, max_length=200)]
BagCode = Annotated[str, StringConstraints(min_length=1, max_length=50)]
FeatureMap = dict[FeatureKey, FeatureValue]


class BagCreate(BaseModel):
    code: BagCode
    features: Annotated[FeatureMap, Field(min_length=1, max_length=5)]

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "code": "B-001",
                    "features": {
                        "lining_color": "酒红",
                        "exterior_color": "藏青",
                        "strap_feature": "宽肩带",
                    },
                },
                {
                    "code": "B-002",
                    "features": {
                        "lining_color": "米白",
                        "exterior_color": "藏青",
                        "strap_feature": "细肩带",
                    },
                },
            ]
        }
    }


class ClaimCreate(BaseModel):
    claimant: Annotated[str, StringConstraints(min_length=1, max_length=100)]
    answers: Annotated[FeatureMap, Field(min_length=1, max_length=5)]

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "claimant": "张同学",
                    "answers": {
                        "lining_color": "酒红",
                        "exterior_color": "藏青",
                    },
                }
            ]
        }
    }


class AnswerCreate(BaseModel):
    feature: FeatureKey
    value: FeatureValue


class CounterCheckCreate(BaseModel):
    bag_code: BagCode
    feature: FeatureKey
    value: FeatureValue
    checked_by: Annotated[str, StringConstraints(min_length=1, max_length=100)] = "柜台"


class HandoverCreate(BaseModel):
    received_by: Annotated[str, StringConstraints(min_length=1, max_length=100)]


class ReturnCreate(BaseModel):
    reason: Annotated[str, StringConstraints(max_length=300)] | None = None


class ErrorBody(BaseModel):
    detail: str
    code: str | None = None
    next_action: dict[str, Any] | None = None
