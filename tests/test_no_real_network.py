import urllib.error
import urllib.request

import pytest

from flowrig import cloud


def test_tests_cannot_reach_the_real_cloud():
    with pytest.raises(urllib.error.URLError):
        urllib.request.urlopen(cloud.DEFAULT_URL, timeout=1)


def test_cloud_transport_is_blocked_too():
    with pytest.raises(cloud.CloudError):
        cloud.http_transport(cloud.DEFAULT_URL, cloud.DEFAULT_KEY, "flowrig_view", {"p_code": "X"})
