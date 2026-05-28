# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
from unittest.mock import patch


def test_health_endpoint_returns_200():
    with patch("app.core.config.settings") as mock_settings:
        mock_settings.COGNITO_USER_POOL_ID = "us-east-1_test"
        mock_settings.COGNITO_CLIENT_ID = "testclient"
        mock_settings.API_VERSION = "v1"
        mock_settings.FRONTEND_URL = "http://localhost:5173"
        mock_settings.CLOUDFRONT_DOMAIN = ""

        from fastapi.testclient import TestClient
        from app.main import app

        client = TestClient(app)
        response = client.get("/health")
        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
