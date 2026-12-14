import base64
import os
import time
import unittest
import uuid
import warnings

import boto3
import oauth
import requests
import urllib3
from kubernetes.client import ApiException, V1Ingress, V1ObjectMeta

from k8s_utils import K8sUtils


@unittest.skipIf(
    os.environ.get("ENV_TYPE") == "customer-hub",
    "Customer-hub CDE detected, skipping test module",
)
class TestIPAllowlists(unittest.TestCase):
    """
    PEB integration test for self-service IP allowlist traffic enforcement.

    Only the user-visible HTTP behavior is tested here: create an allowlist,
    update which ingresses it applies to, delete it, and verify the endpoint
    responds accordingly at each step. This requires the real product
    endpoints, nginx controllers and p14c-bootstrap present in the PEB
    environment but not in the self-service microservice test environment.

    SSM payload contents, ConfigMap reconciliation details, API status values
    and validation/negative paths are intentionally left to the microservice
    integration suite. That suite does not provide external traffic against
    real product ingresses, which is the reason this test belongs in PEB.

    The restrictive CIDR is real production attack surface while stamped:
    other callers to that admin endpoint on a shared CI cluster also receive
    403. The test keeps each restricted window short and tearDown always
    deletes the SSM parameter so no restrictive stamp stays behind.
    """

    # Standard products whose ingresses are always present in platform
    # environments (self-service models product_mapping).
    product_to_ingress = {
        "pingfederate-admin-api": "pingfederate-admin-ingress",
        "pingdirectory": "pingdirectory-http-ingress",
    }
    # RFC 5737 TEST-NET-3 documentation range: never a real client source,
    # guaranteed to deny the CI runner's egress IP while stamped.
    restrictive_cidr = "203.0.113.0/24"

    IP_ALLOWLIST_ANNOTATION = "nginx.ingress.kubernetes.io/whitelist-source-range"
    SS_INGRESS_ALLOWLIST_NAME_ANNOTATION = "self-service.allowlist/name"
    SS_RESOURCE_STATUS_ANNOTATION = "self-service.metadata.pingidentity.com/status"
    ALLOWLIST_CM_LABEL = "self-service.allowlist/managed=true"

    @classmethod
    def setUpClass(cls) -> None:
        cls.namespace = os.getenv("PING_CLOUD_NAMESPACE", "ping-cloud")
        cls.tenant_name = os.getenv("TENANT_NAME")
        cls.tenant_domain = os.getenv("TENANT_DOMAIN")
        cls.region = os.getenv("REGION", "us-west-2")
        cls.allowlist_prefix = os.getenv(
            "CUSTOMER_IP_ALLOWLISTS_SSM_PATH_PREFIX", "/pcpt/customer/ip-allowlist"
        )
        # ci-cd clusters share an AWS account, so names must be cluster-scoped
        # to prevent one cluster's test sweeps deleting another's SSM state.
        cls.cluster_name = (os.getenv("CLUSTER_NAME", "local").lower()) or "local"
        cls.test_run_id = uuid.uuid4().hex[:5]
        cls.test_prefix = f"test-allowlist-{cls.cluster_name}-"
        cls.run_prefix = f"{cls.test_prefix}{cls.test_run_id}"
        cls.api_url = f"https://self-service-api.{cls.tenant_domain}/api/v1/ip-allowlists"
        cls.poll_timeout = 240
        cls.poll_interval = 5

        cls.k8s_utils = K8sUtils()
        cls.ssm = boto3.client("ssm", region_name=cls.region)

        warnings.filterwarnings(
            "ignore", category=urllib3.exceptions.InsecureRequestWarning
        )

        cls.headers = {"Authorization": f"Bearer {cls.get_self_service_token()}"}

        # Probe the host rule of the actual ingresses being stamped rather
        # than constructing URLs from patterns (admin UI hostnames differ).
        cls.endpoint_urls = {}
        for product, ingress_name in cls.product_to_ingress.items():
            ingress = cls.k8s_utils.network_client.read_namespaced_ingress(
                namespace=cls.namespace, name=ingress_name
            )
            host = ingress.spec.rules[0].host
            if not host:
                raise AssertionError(f"No host rule on {ingress_name}; cannot probe traffic")
            cls.endpoint_urls[product] = f"https://{host}/"

        cls.cleanup_leftover_resources()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.cleanup_leftover_resources()

    @classmethod
    def get_self_service_token(cls) -> str:
        # The customer SSO app credentials and token issuer are already in a
        # K8s secret shipped with self-service; PingOne Management API calls
        # are unnecessary for a client-credentials token.
        sso_secret = cls.k8s_utils.get_namespaced_secret(
            name="self-service-p14c-sso-secret", namespace=cls.namespace
        )
        secret = sso_secret.data
        app_id = base64.b64decode(secret["P1AS_SSO_APP_CLIENT_ID"]).decode("utf-8")
        app_secret = base64.b64decode(secret["P1AS_SSO_APP_CLIENT_SECRET"]).decode(
            "utf-8"
        )
        issuer = base64.b64decode(secret["P1AS_ISSUER"]).decode("utf-8")

        # ss-ping is the self-service API's PING_ADMIN scope gate.
        return oauth.get_token(
            app_id=app_id,
            app_secret=app_secret,
            app_token_url=f"{issuer}/token",
            scopes="ss-ping",
        )

    # ------------------------------------------------------------------
    # Cleanup / state helpers
    #
    # The hourly ci-cd cleanup removes cluster resources but never SSM, and
    # pipeline teardown purges the SSM-event SQS queue - so SSM leftovers
    # and event loss must be handled by these sweeps, not by the cluster.
    # ------------------------------------------------------------------

    @classmethod
    def delete_ssm_params(cls, name_prefix: str):
        """Delete all SSM parameters whose full name starts with name_prefix."""
        try:
            paginator = cls.ssm.get_paginator("describe_parameters")
            for page in paginator.paginate(
                ParameterFilters=[
                    {"Key": "Name", "Option": "BeginsWith", "Values": [name_prefix]}
                ]
            ):
                for param in page["Parameters"]:
                    try:
                        cls.ssm.delete_parameter(Name=param["Name"])
                        print(f"Deleted SSM parameter: {param['Name']}")
                    except Exception as ex:
                        print(f"Error deleting parameter {param['Name']}: {ex}")
        except Exception as ex:
            print(f"Error listing parameters with prefix {name_prefix}: {ex}")

    @classmethod
    def list_allowlist_cms(cls, name_prefix: str):
        """List allowlist ConfigMaps whose name starts with name_prefix."""
        cms = cls.k8s_utils.core_client.list_namespaced_config_map(
            namespace=cls.namespace,
            label_selector=cls.ALLOWLIST_CM_LABEL,
        )
        return [cm for cm in cms.items if cm.metadata.name.startswith(name_prefix)]

    @classmethod
    def direct_delete_cms(cls, name_prefix: str):
        """Delete allowlist ConfigMaps directly. Fallback only - see tearDown."""
        for cm in cls.list_allowlist_cms(name_prefix):
            try:
                cls.k8s_utils.core_client.delete_namespaced_config_map(
                    namespace=cls.namespace, name=cm.metadata.name
                )
                print(f"Deleted allowlist ConfigMap: {cm.metadata.name}")
            except ApiException as ex:
                if ex.status != 404:
                    print(f"Error deleting CM {cm.metadata.name}: {ex.status}")

    @classmethod
    def strip_test_stamps(cls, name_prefix: str):
        """Remove allowlist annotations stamped by a test allowlist from the
        product ingresses. Null-valued annotations in a merge patch delete
        the keys - popping them from a local copy would be a no-op."""
        for ingress_name in cls.product_to_ingress.values():
            try:
                ingress = cls.k8s_utils.network_client.read_namespaced_ingress(
                    namespace=cls.namespace, name=ingress_name
                )
            except ApiException as ex:
                if ex.status == 404:
                    continue
                raise
            annotations = ingress.metadata.annotations or {}
            stamped_by = annotations.get(cls.SS_INGRESS_ALLOWLIST_NAME_ANNOTATION, "")
            if not stamped_by.startswith(name_prefix):
                continue
            patch_body = V1Ingress(
                metadata=V1ObjectMeta(
                    name=ingress_name,
                    annotations={
                        cls.IP_ALLOWLIST_ANNOTATION: None,
                        cls.SS_INGRESS_ALLOWLIST_NAME_ANNOTATION: None,
                        cls.SS_RESOURCE_STATUS_ANNOTATION: None,
                    },
                )
            )
            cls.k8s_utils.network_client.patch_namespaced_ingress(
                name=ingress_name, namespace=cls.namespace, body=patch_body
            )
            print(f"Stripped leftover allowlist stamps on {ingress_name}")

    @classmethod
    def cleanup_leftover_resources(cls):
        """Sweep test state for THIS cluster only (SSM, CMs, stamps).

        Older un-scoped test-allowlist-* SSM parameters are left untouched:
        they may belong to another cluster's in-flight run.
        """
        cls.delete_ssm_params(f"{cls.allowlist_prefix}/{cls.test_prefix}")
        cls.direct_delete_cms(cls.test_prefix)
        cls.strip_test_stamps(cls.test_prefix)

    # ------------------------------------------------------------------
    # API helpers
    # ------------------------------------------------------------------

    def run_name(self, slug: str) -> str:
        # Per-test names stop tests from colliding on SSM/API state.
        return f"{self.run_prefix}-{slug}"

    @classmethod
    def allowlist_url(cls, name: str = "") -> str:
        return f"{cls.api_url}/{name}" if name else cls.api_url

    @classmethod
    def api_post(cls, payload: dict):
        return requests.post(
            cls.allowlist_url(), json=payload, headers=cls.headers, verify=False
        )

    @classmethod
    def api_put(cls, name: str, payload: dict):
        return requests.put(
            cls.allowlist_url(name), json=payload, headers=cls.headers, verify=False
        )

    @classmethod
    def api_delete(cls, name: str):
        return requests.delete(cls.allowlist_url(name), headers=cls.headers, verify=False)

    @classmethod
    def first_product(cls) -> str:
        return next(iter(cls.product_to_ingress))

    @classmethod
    def second_product(cls) -> str:
        return list(cls.product_to_ingress)[1]

    # ------------------------------------------------------------------
    # Bootstrap reconciliation polling and endpoint assertions
    # ------------------------------------------------------------------

    @classmethod
    def poll_until(cls, condition_fn, description: str, timeout: int = None):
        """Poll until condition_fn returns truthy; the p14c-bootstrap
        reconciles SSM changes asynchronously."""
        timeout = cls.poll_timeout if timeout is None else timeout
        deadline = time.time() + timeout
        last_result = None
        while time.time() < deadline:
            try:
                last_result = condition_fn()
                if last_result:
                    return
            except ApiException:
                pass
            time.sleep(cls.poll_interval)
        raise AssertionError(
            f"Timed out after {timeout}s waiting for: {description}. "
            f"Last state: {last_result}"
        )

    @classmethod
    def get_ingress_annotations(cls, name: str):
        try:
            ingress = cls.k8s_utils.network_client.read_namespaced_ingress(
                namespace=cls.namespace, name=name
            )
            return ingress.metadata.annotations or {}
        except ApiException as ex:
            if ex.status == 404:
                return None
            raise

    @classmethod
    def any_ingress_stamped_by(cls, name_prefix: str):
        for ingress_name in cls.product_to_ingress.values():
            annotations = cls.get_ingress_annotations(ingress_name) or {}
            if annotations.get(
                cls.SS_INGRESS_ALLOWLIST_NAME_ANNOTATION, ""
            ).startswith(name_prefix):
                return ingress_name
        return None

    def setUp(self) -> None:
        # Wait for prior tests' async deletions before claiming shared
        # ingresses again, otherwise creates can 400 'already assigned'.
        def drained():
            if self.list_allowlist_cms(self.test_prefix):
                return False
            return self.any_ingress_stamped_by(self.test_prefix) is None

        try:
            self.poll_until(drained, "drain of prior allowlist test state")
        except AssertionError:
            print("Drain-gate timed out; applying direct cleanup fallback")
            self.direct_delete_cms(self.test_prefix)
            self.strip_test_stamps(self.test_prefix)

    def tearDown(self) -> None:
        # Delete only the SSM parameters. The bootstrap reads the CM to know
        # which ingresses to strip, so deleting the CM out-of-band would
        # blind its delete path. Direct K8s cleanup is the fallback only.
        self.delete_ssm_params(f"{self.allowlist_prefix}/{self.run_prefix}")
        try:
            self.poll_until(
                self.run_state_drained,
                "bootstrap drain of this run's allowlist state",
                timeout=120,
            )
        except AssertionError:
            print("Bootstrap drain timed out; applying direct cleanup fallback")
            self.direct_delete_cms(self.run_prefix)
            self.strip_test_stamps(self.run_prefix)

    def run_state_drained(self) -> bool:
        if self.list_allowlist_cms(self.run_prefix):
            return False
        return self.any_ingress_stamped_by(self.run_prefix) is None

    def endpoint_status(self, product: str):
        """Hit a real product endpoint; None indicates a transport error.

        Any status except 403 is accessible at the nginx allowlist layer;
        the application itself may answer 401/404 before authentication."""
        try:
            return requests.get(
                self.endpoint_urls[product],
                verify=False,
                timeout=15,
                allow_redirects=False,
            ).status_code
        except requests.exceptions.RequestException:
            return None

    def endpoint_reachable(self, product: str) -> bool:
        status = self.endpoint_status(product)
        return status is not None and status != 403

    def endpoint_denied(self, product: str) -> bool:
        return self.endpoint_status(product) == 403

    def assert_reachable(self, product: str) -> None:
        status = self.endpoint_status(product)
        print(f"Baseline HTTP status for {product}: {status} ({self.endpoint_urls[product]})")
        self.assertIsNotNone(status, f"Cannot reach {product} endpoint")
        self.assertNotEqual(status, 403, f"{product} is unexpectedly denied before create")

    # ------------------------------------------------------------------
    # Full traffic behavior: API create -> update -> delete, verified
    # against real endpoints just as an external user would experience it.
    # ------------------------------------------------------------------

    def test_ip_allowlist_traffic_lifecycle(self):
        """Restrictive create denies both products; update drops one; delete
        releases the other. No SSM/annotation internals are asserted here."""
        allowlist_name = self.run_name("traffic")
        kept_product = self.first_product()
        dropped_product = self.second_product()

        for product in self.product_to_ingress:
            self.assert_reachable(product)

        created = self.api_post(
            {
                "name": allowlist_name,
                "description": "PEB traffic behavior integration test",
                "allowlist": [self.restrictive_cidr],
                "ingresses": list(self.product_to_ingress.keys()),
            }
        )
        self.assertEqual(created.status_code, 201, created.text)

        # Create: both real product paths are now denied at the nginx layer.
        for product in self.product_to_ingress:
            self.poll_until(
                lambda product=product: self.endpoint_denied(product),
                f"{product} returns 403 after restrictive allowlist create",
            )

        # Update: kept product remains denied; dropped product is released.
        updated = self.api_put(
            allowlist_name,
            {
                "description": "PEB traffic behavior integration test",
                "allowlist": [self.restrictive_cidr],
                "ingresses": [kept_product],
            },
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.poll_until(
            lambda: self.endpoint_reachable(dropped_product)
            and self.endpoint_denied(kept_product),
            f"{dropped_product} recovers while {kept_product} stays denied "
            "after allowlist update",
        )

        # Delete: the kept product must also become reachable again.
        deleted = self.api_delete(allowlist_name)
        self.assertEqual(deleted.status_code, 204, deleted.text)
        self.poll_until(
            lambda: self.endpoint_reachable(kept_product),
            f"{kept_product} becomes reachable again after allowlist delete",
        )


if __name__ == "__main__":
    unittest.main()
