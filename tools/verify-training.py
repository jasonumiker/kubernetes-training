#!/usr/bin/env python3
"""Run the README scenarios without requiring interactive browsers or terminals."""

import argparse
import concurrent.futures
import http.cookiejar
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request


ROOT = Path(__file__).resolve().parent.parent
os.chdir(ROOT)
KUSTOMIZATIONS = ("argo-rollouts", "istio/legacy-ingress-gateway",
                  "keda-example/rabbitmq", "kustomize/dev", "kustomize/prod",
                  "kustomize/stg", "probe-test-app")
CHARTS = {
    "prometheus-community/kube-prometheus-stack": "monitoring/install-prometheus.sh",
    "prometheus-community/prometheus-adapter": "monitoring/install-prometheus.sh",
    "istio/base": "istio/install-istio.sh",
    "istio/istiod": "istio/install-istio.sh",
    "istio/gateway": "istio/install-istio.sh",
    "kiali/kiali-server": "istio/install-istio.sh",
    "kedacore/keda": "keda-example/install-keda.sh",
    "traefik/traefik": "ingress/install-traefik.sh",
    "gatekeeper/gatekeeper": "README.md",
    "argo-helm/argo-cd": "README.md",
    "argo/argo-rollouts": "argo-rollouts/install-argo-rollouts.sh",
}


class Failure(Exception):
    pass


def run(*args, check=True, env=None, cwd=None):
    result = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, cwd=cwd)
    if check and result.returncode:
        raise Failure("{}: {}".format(" ".join(map(str, args)),
                                       result.stderr.strip() or result.stdout.strip()))
    return result


def output(*args):
    return run(*args).stdout.strip()


def k(*args, check=True, env=None):
    return run("kubectl", *args, check=check, env=env)


def ko(*args):
    return k(*args).stdout.strip()


def j(resource, name, namespace=None):
    args = ["get", resource, name, "-o", "json"]
    if namespace:
        args.extend(("-n", namespace))
    return json.loads(ko(*args))


def apply(path):
    k("apply", "-f", path)


def wait_for(label, predicate, timeout=180):
    until = time.monotonic() + timeout
    while time.monotonic() < until:
        try:
            value = predicate()
            if value:
                return value
        except (Failure, urllib.error.URLError, TimeoutError):
            pass
        time.sleep(3)
    raise Failure("Timed out: " + label)


def assert_that(value, message):
    if not value:
        raise Failure(message)


def pod(name):
    return j("pod", name)


def ready(name):
    return any(c.get("type") == "Ready" and c.get("status") == "True"
               for c in pod(name).get("status", {}).get("conditions", []))


def wait_pod(name, timeout=180):
    wait_for(name + " ready", lambda: ready(name), timeout)


def rollout(resource, name, namespace=None, timeout=180):
    args = ["rollout", "status", resource + "/" + name, "--timeout={}s".format(timeout)]
    if namespace:
        args.extend(("-n", namespace))
    k(*args)


def pods(selector):
    data = json.loads(ko("get", "pods", "-l", selector, "-o", "json"))
    return data["items"]


def endpoint(name, path="/", port=None, body=None):
    url = "http://localhost" + (":" + str(port) if port else "") + path
    data = urllib.parse.urlencode(body).encode() if body else None
    try:
        with urllib.request.urlopen(url, data=data, timeout=4) as response:
            return response.read().decode(errors="replace")
    except urllib.error.HTTPError as exc:
        if port == 8001 and exc.code == 403:
            return exc.read().decode(errors="replace")
        raise


def http(label, path="/", port=None, contains=None):
    def get():
        text = endpoint("", path, port)
        return text if contains is None or contains.lower() in text.lower() else False
    return wait_for(label, get)


def script(path, noninteractive=False):
    if noninteractive:
        wrapper = ('docker() { local arg; local -a args=(); for arg in "$@"; do '
                   '[[ $arg == -it ]] || args+=("$arg"); done; command docker "${args[@]}"; }; '
                   'export -f docker; bash "$1"')
        run("bash", "-c", wrapper, "_", str(ROOT / path), cwd=ROOT / Path(path).parent)
    else:
        run("bash", str(ROOT / path), cwd=ROOT / Path(path).parent)


def chart_pins():
    pins = {}
    for chart, path in CHARTS.items():
        text = (ROOT / path).read_text()
        pattern = re.escape(chart) + r"(?:(?!\n\n).)*?--version[= ]+([0-9.]+)"
        match = re.search(pattern, text, re.S)
        if not match:
            raise Failure("No pin for " + chart + " in " + path)
        pins[chart] = match.group(1)
    return pins


def images():
    found = set()
    for path in ROOT.rglob("*.yaml"):
        for line in path.read_text().splitlines():
            match = re.match(r"\s*(?:-\s*)?image:\s*([^\s#]+)", line)
            if match and ":" in match.group(1) and not match.group(1).startswith("$"):
                found.add(match.group(1))
    found.update(("jasonumiker/probe-test-app:v1", "jasonumiker/probe-test-app:v2",
                  "mirror.gcr.io/debian:trixie"))
    return found


def static(args):
    for path in ROOT.rglob("*.sh"):
        if path.is_file():
            run("bash", "-n", str(path))
    for path in KUSTOMIZATIONS:
        output("kubectl", "kustomize", path)
    yamls = [path for path in sorted(ROOT.rglob("*.yaml"))
             if path.name != "kustomization.yaml" and
             re.search(r"(?m)^kind:", path.read_text())]
    with tempfile.TemporaryDirectory() as tmp:
        directory = Path(tmp)
        (directory / "kustomization.yaml").write_text(
            "apiVersion: kustomize.config.k8s.io/v1beta1\nkind: Kustomization\n"
            "resources:\n- resource.yaml\n")
        for path in yamls:
            shutil.copyfile(path, directory / "resource.yaml")
            output("kubectl", "kustomize", str(directory))
    # Parse README's command/image pins against their backing manifests.
    pins = chart_pins()
    for chart, version in pins.items():
        if chart.startswith("istio/"):
            assert_that(version == pins["istio/base"], "Istio versions disagree")
    text = (ROOT / "README.md").read_text()
    for chart, version in pins.items():
        if chart in ("argo/argo-rollouts", "traefik/traefik"):
            continue
        name = chart.rsplit("/", 1)[-1]
        assert_that((chart in text and version in text) or name + "-" + version in text,
                    "README pin missing: " + chart)
    argo = (ROOT / "argocd/argo-rollouts-app.yaml").read_text()
    assert_that("targetRevision: " + pins["argo/argo-rollouts"] in argo,
                "Argo CD Rollouts pin differs from install script")
    assert_that(re.search(r"ref=v[0-9.]+", (ROOT / "istio/install-istio.sh").read_text()),
                "Gateway API ref is not pinned")
    print("Shell syntax, {} Kubernetes YAML files, 7 Kustomize builds and chart pin consistency: OK"
          .format(len(yamls)))
    if args.charts:
        for chart, version in pins.items():
            text = output("helm", "show", "chart", chart, "--version", version)
            assert_that(re.search(r"^version: " + re.escape(version) + r"$", text, re.M),
                        "Helm chart mismatch: " + chart)
            values = {"prometheus-community/kube-prometheus-stack": "monitoring/prometheus-stack-values.yaml",
                      "prometheus-community/prometheus-adapter": "monitoring/prometheus-adapter-values.yaml",
                      "kiali/kiali-server": "istio/kiali-values.yaml"}.get(chart)
            command = ("helm", "template", "verify", chart, "--version", version)
            if values:
                command += ("-f", values)
            output(*command)
        print("Helm chart pins: OK")
    if args.images:
        def inspect(image):
            def manifest(*manifest_args):
                for attempt in range(3):
                    try:
                        return json.loads(output("docker", "manifest", "inspect", *manifest_args))
                    except Failure as exc:
                        message = str(exc).lower()
                        transient = "toomanyrequests" in message or "quota exceeded" in message or "rate limit" in message
                        if not transient:
                            raise
                        if attempt == 2:
                            return None
                        time.sleep((attempt + 1) * 10)
            data = manifest(image)
            if data is None:
                return "SKIPPED " + image
            platforms = {m["platform"]["architecture"] for m in data.get("manifests", [])
                         if m.get("platform", {}).get("os") == "linux"}
            if not platforms and "manifests" not in data:
                details = manifest("-v", image)
                if details is None:
                    return "SKIPPED " + image
                if isinstance(details, dict):
                    details = [details]
                platforms = {entry["Descriptor"]["platform"]["architecture"] for entry in details
                             if entry.get("Descriptor", {}).get("platform", {}).get("os") == "linux"}
            assert_that({"amd64", "arm64"} <= platforms, image + ": " + str(platforms))
            return image
        failures = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            futures = {pool.submit(inspect, image): image for image in sorted(images())}
            for future in concurrent.futures.as_completed(futures):
                try:
                    print("Image: " + future.result())
                except Failure as exc:
                    failures.append(str(exc))
        if failures:
            raise Failure("; ".join(sorted(failures)))


def workloads():
    apply("probe-test-app/probe-test-app-pod.yaml")
    wait_pod("probe-test-app")
    apply("probe-test-app/probe-test-app-service.yaml")
    apply("probe-test-app/probe-test-app-pod-2.yaml")
    wait_pod("probe-test-app-2")
    http("probe service", port=8000, contains="probe-test-app")
    names = set()
    for _ in range(30):
        text = endpoint("", port=8000)
        match = re.search(r"probe-test-app(?:-2)?", text)
        if match:
            names.add(match.group())
    assert_that(names == {"probe-test-app", "probe-test-app-2"},
                "Service did not balance across both pods: " + str(names))
    for probe in ("readyz", "livez"):
        with tempfile.TemporaryDirectory() as tmp:
            port = 18080
            log = open(Path(tmp) / "port-forward.log", "w")
            process = subprocess.Popen(["kubectl", "port-forward", "pod/probe-test-app",
                                        "{}:8080".format(port)], stdout=log, stderr=log)
            try:
                http("pod port-forward", port=port, contains="probe-test-app")
                assert_that("Unhealthy" in endpoint("", port=port, body={probe: "1"}),
                            "Could not toggle " + probe)
                if probe == "readyz":
                    wait_for("pod not ready", lambda: not ready("probe-test-app"))
                    for _ in range(5):
                        assert_that("probe-test-app-2" in endpoint("", port=8000),
                                    "Not-ready pod received service traffic")
                    assert_that("Healthy" in endpoint("", port=port, body={probe: "1"}),
                                "Could not restore readiness")
                    wait_pod("probe-test-app")
                else:
                    wait_for("liveness restart", lambda: pod("probe-test-app")["status"]
                             ["containerStatuses"][0]["restartCount"] >= 1)
                    wait_pod("probe-test-app")
                    assert_that("Healthy" in endpoint("", port=port), "Liveness did not heal")
            finally:
                process.terminate()
                process.wait()
                log.close()
    k("delete", "pods", "probe-test-app", "probe-test-app-2")
    apply("probe-test-app/probe-test-app-replicaset.yaml")
    wait_for("three replicas", lambda: len(pods("app.kubernetes.io/name=probe-test-app")) == 3)
    k("scale", "replicaset", "probe-test-app", "--replicas=2")
    wait_for("two replicas", lambda: len(pods("app.kubernetes.io/name=probe-test-app")) == 2)
    k("delete", "replicaset", "probe-test-app")
    k("wait", "--for=delete", "pod", "-l", "app.kubernetes.io/name=probe-test-app",
      "--timeout=120s")
    apply("probe-test-app/probe-test-app-deployment.yaml")
    rollout("deployment", "probe-test-app")
    k("set", "image", "deployment/probe-test-app", "probe-test-app=jasonumiker/probe-test-app:v2")
    rollout("deployment", "probe-test-app")
    assert_that(j("deployment", "probe-test-app")["spec"]["template"]["spec"]["containers"]
                [0]["image"].endswith(":v2"), "Deployment v2 not applied")
    http("v2 response", port=8000, contains="Version 2")
    k("rollout", "undo", "deployment/probe-test-app")
    rollout("deployment", "probe-test-app")
    assert_that(j("deployment", "probe-test-app")["spec"]["template"]["spec"]["containers"]
                [0]["image"].endswith(":v1"), "Deployment rollback did not restore v1")
    selected = pods("app.kubernetes.io/name=probe-test-app")[0]["metadata"]["name"]
    k("label", "pod", selected, "app.kubernetes.io/name-")
    wait_for("replacement after quarantine", lambda: len(pods("app.kubernetes.io/name=probe-test-app")) == 3)
    k("delete", "pod", selected)
    apply("sidecar-and-init-containers/sidecar.yaml")
    wait_pod("pod-with-sidecar")
    wait_for("sidecar log", lambda: "20" in ko("exec", "pod-with-sidecar", "-c",
             "sidecar-container", "--", "cat", "/usr/share/nginx/html/app.txt"))
    k("exec", "pod-with-sidecar", "-c", "sidecar-container", "--", "bash", "-c",
      "command -v curl || (apt-get update && apt-get install -y curl)")
    wait_for("sidecar HTTP", lambda: "20" in ko("exec", "pod-with-sidecar", "-c",
             "sidecar-container", "--", "curl", "-fsS", "http://localhost:80/app.txt"))
    apply("sidecar-and-init-containers/init.yaml")
    wait_for("first init container", lambda: pod("myapp-pod").get("status", {})
             .get("initContainerStatuses", [{}])[0].get("state", {}).get("waiting"))
    apply("sidecar-and-init-containers/services-init-requires.yaml")
    wait_pod("myapp-pod")
    k("delete", "pod", "myapp-pod", "pod-with-sidecar")
    k("delete", "service", "myservice", "mydb")
    apply("pvs-and-statefulsets/hostpath-provisioner.yaml")
    rollout("deployment", "hostpath-provisioner", "kube-system")
    apply("pvs-and-statefulsets/pvc.yaml")
    assert_that(j("pvc", "test-pvc")["status"]["phase"] == "Pending", "PVC was not pending")
    apply("pvs-and-statefulsets/pod.yaml")
    wait_pod("nginx")
    wait_for("PVC bound", lambda: j("pvc", "test-pvc")["status"]["phase"] == "Bound")
    apply("pvs-and-statefulsets/service.yaml")
    http("nginx service", port=8001)
    k("exec", "nginx", "--", "bash", "-c",
      "echo 'Data on PV' > /usr/share/nginx/html/index.html")
    assert_that("Data on PV" in http("written PV data", port=8001, contains="Data on PV"),
                "PV data unavailable")
    k("delete", "pod", "nginx")
    apply("pvs-and-statefulsets/pod.yaml")
    wait_pod("nginx")
    http("retained PV data", port=8001, contains="Data on PV")
    k("delete", "service", "nginx")
    k("delete", "pod", "nginx")
    k("delete", "pvc", "test-pvc")
    k("apply", "-k", "keda-example/rabbitmq")
    rollout("statefulset", "rabbitmq")
    volume = j("pvc", "rabbitmq-data-rabbitmq-0")["spec"]["volumeName"]
    k("delete", "pod", "rabbitmq-0")
    rollout("statefulset", "rabbitmq")
    wait_pod("rabbitmq-0")
    assert_that(j("pvc", "rabbitmq-data-rabbitmq-0")["spec"]["volumeName"] == volume,
                "RabbitMQ changed PV")
    data = ko("get", "secret", "rabbitmq-definitions", "-o",
              r"jsonpath={.data.definitions\.json}")
    import base64
    assert_that("admin" in base64.b64decode(data).decode(), "RabbitMQ definitions missing")


def monitoring():
    script("monitoring/install-prometheus.sh", noninteractive=True)
    rollout("deployment", "adapter-prometheus-adapter", "monitoring", 300)
    rollout("statefulset", "prometheus-prometheus-kube-prometheus-prometheus", "monitoring", 300)
    wait_for("metrics API", lambda: k("top", "nodes", check=False).returncode == 0, 240)
    k("top", "pods")
    k("top", "pods", "-n", "monitoring")
    http("Prometheus", port=9090, contains="Prometheus")
    http("Grafana", port=3000, contains="Grafana")


def hpa():
    k("scale", "deployment", "probe-test-app", "--replicas=1")
    wait_for("HPA initial single replica",
             lambda: len(pods("app.kubernetes.io/name=probe-test-app")) == 1)
    apply("probe-test-app/probe-test-app-hpa.yaml")
    wait_for("HPA sees initial replica",
             lambda: j("hpa", "probe-test-app")["status"].get("currentReplicas") == 1)
    def cpu_metrics():
        metrics = j("hpa", "probe-test-app")["status"].get("currentMetrics", [])
        return any(m.get("resource", {}).get("name") == "cpu" and
                   m["resource"].get("current", {}).get("averageUtilization") is not None
                   for m in metrics)
    wait_for("HPA receives named CPU metrics", cpu_metrics, 240)
    apply("probe-test-app/generate-load-app-replicaset.yaml")
    def scaled():
        return j("hpa", "probe-test-app")["status"].get("currentReplicas", 0) > 1
    wait_for("HPA scale out", scaled, 240)
    k("delete", "replicaset", "generate-load-app")
    wait_for("HPA scale in", lambda: j("hpa", "probe-test-app")["status"]
             .get("currentReplicas", 0) == 1, 600)


def limits():
    apply("limit-examples/cpu-stressor.yaml")
    rollout("deployment", "cpu-stressor")
    stress_pod = pods("app=cpu-stressor")[0]["metadata"]["name"]
    def throttled():
        query = 'container_cpu_cfs_throttled_seconds_total{pod="' + stress_pod + '"}'
        data = json.loads(endpoint("", "/api/v1/query?query=" + urllib.parse.quote(query), 9090))
        return any(float(item["value"][1]) > 0 for item in data["data"]["result"])
    wait_for("CPU throttling metric", throttled, 240)
    k("delete", "deployment", "cpu-stressor")
    apply("limit-examples/memory-stressor.yaml")
    def oom():
        statuses = pod("memory-stressor").get("status", {}).get("containerStatuses", [])
        return any("OOMKilled" in str(s.get("lastState", {})) or
                   "OOMKilled" in str(s.get("state", {})) for s in statuses)
    wait_for("OOMKilled", oom)
    k("delete", "pod", "memory-stressor")


def keda():
    script("keda-example/install-keda.sh")
    rollout("deployment", "keda-operator", "keda", 240)
    apply("keda-example/consumer.yaml")
    apply("keda-example/keda-scaled-object.yaml")
    wait_for("KEDA scales to zero", lambda: not pods("app=rabbitmq-consumer"), 180)
    apply("keda-example/publisher.yaml")
    k("wait", "--for=condition=complete", "job/rabbitmq-publish", "--timeout=180s")
    wait_for("KEDA scales consumer", lambda: any(p.get("status", {}).get("phase") == "Running"
             for p in pods("app=rabbitmq-consumer")), 180)
    wait_for("KEDA drains queue", lambda: not pods("app=rabbitmq-consumer"), 300)
    apply("cronjob/cronjob.yaml")
    def job():
        data = json.loads(ko("get", "jobs", "-o", "json"))
        return any(x["metadata"]["name"].startswith("hello-") for x in data["items"])
    wait_for("CronJob launches Job", job, 100)
    k("delete", "cronjob", "hello")


def rbac():
    api = j("pod", "kube-apiserver-docker-desktop", "kube-system")
    command = api["spec"]["containers"][0]["command"]
    if not any("--token-auth-file=" in arg for arg in command):
        uid = api["metadata"]["uid"]
        script("k8s-authz/setup-tokens-on-cluster.sh", noninteractive=True)
        wait_for("API server restart", lambda: j("pod", "kube-apiserver-docker-desktop",
                 "kube-system")["metadata"]["uid"] != uid, 180)
    wait_for("API server ready", lambda: k("get", "--raw", "/readyz", check=False)
             .returncode == 0, 180)
    apply("k8s-authz/team1.yaml")
    apply("k8s-authz/team2.yaml")
    with tempfile.TemporaryDirectory() as tmp:
        config = Path(tmp) / ".kube" / "config"
        config.parent.mkdir()
        config.write_text(output("kubectl", "config", "view", "--raw", "-o", "json"))
        env = dict(os.environ, HOME=tmp, KUBECONFIG=str(config))
        result = run("bash", str(ROOT / "k8s-authz/add-users-kubeconfig.sh"), env=env)
        assert_that("docker-desktop-jane" in result.stdout, "Jane context missing")
        jane = ("--context", "docker-desktop-jane")
        john = ("--context", "docker-desktop-john")
        wait_for("API token auth", lambda: k("get", "pods", *jane, check=False,
                 env=env).returncode == 0, 180)
        assert_that(k("get", "pods", "-A", *jane, check=False, env=env).returncode != 0,
                    "Jane can list all namespaces")
        assert_that(k("get", "pods", "-n", "team2", *jane, check=False, env=env).returncode != 0,
                    "Jane can list team2")
        assert_that(k("get", "pods", *john, check=False, env=env).returncode == 0,
                    "John cannot list team2")
        assert_that(k("get", "pods", "-n", "team1", *john, check=False, env=env).returncode != 0,
                    "John can list team1")


def ingress():
    script("ingress/install-traefik.sh")
    rollout("deployment", "traefik", "traefik")
    apply("ingress/probe-test-app-ingress.yaml")
    http("Traefik probe route", contains="probe-test-app")
    apply("ingress/nyancat.yaml")
    rollout("deployment", "nyancat")
    apply("ingress/nyancat-ingress.yaml")
    http("Traefik nyancat", path="/nyancat/", contains="nyan")
    headers = output("curl", "-sS", "-D", "-", "-o", "/dev/null", "http://localhost/nyancat")
    assert_that("302" in headers and "location: http://localhost/nyancat/" in headers.lower(),
                "nyancat redirect failed")
    k("delete", "ingress", "probe-test-app", "nyancat")
    run("helm", "uninstall", "traefik", "-n", "traefik")
    k("delete", "hpa", "probe-test-app")
    k("delete", "deployment", "probe-test-app", "nyancat")
    k("delete", "service", "probe-test-app", "nyancat")


def istio():
    script("istio/install-istio.sh")
    rollout("deployment", "istiod", "istio-system")
    k("label", "namespace", "default", "istio-injection=enabled", "--overwrite")
    apply("istio/bookinfo/platform/kube/bookinfo.yaml")
    for name in ("productpage-v1", "reviews-v1", "reviews-v2", "reviews-v3", "details-v1",
                 "ratings-v1"):
        rollout("deployment", name)
    apply("istio/bookinfo/gateway-api/bookinfo-gateway.yaml")
    http("Bookinfo productpage", path="/productpage", contains="Book Details")
    assert_that("kiali" in http("Kiali", path="/kiali", port=20001, contains="kiali").lower(),
                "Kiali missing")
    k("create", "token", "kiali", "-n", "istio-system")
    apply("istio/bookinfo/platform/kube/bookinfo-versions.yaml")
    apply("istio/bookinfo/gateway-api/route-all-v1.yaml")
    wait_for("v1 routing", lambda: "reviews-v1-" in endpoint("", path="/productpage"))
    apply("istio/bookinfo/gateway-api/route-reviews-90-10.yaml")
    def weighted():
        return any("reviews-v2-" in endpoint("", path="/productpage") for _ in range(10))
    wait_for("weighted v2 routing", weighted, 60)
    apply("istio/bookinfo/gateway-api/route-jason-v2.yaml")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    data = urllib.parse.urlencode({"username": "jason", "passwd": "anything"}).encode()
    opener.open("http://localhost/login", data=data, timeout=4).read()
    def jason():
        with opener.open("http://localhost/productpage", timeout=4) as response:
            return "reviews-v2-" in response.read().decode()
    wait_for("Jason v2 routing", jason)
    wait_for("anonymous v1 routing", lambda: "reviews-v1-" in endpoint("", path="/productpage"))
    run("bash", "istio/bookinfo/platform/kube/cleanup.sh")
    run("helm", "install", "istio-ingress", "istio/gateway", "--create-namespace", "-n",
        "istio-ingress", "--wait", "--version=" + chart_pins()["istio/gateway"])
    k("apply", "-k", "istio/legacy-ingress-gateway")
    rollout("deployment", "probe-test-app")
    http("legacy Istio gateway", contains="probe-test-app")
    run("helm", "uninstall", "istio-ingress", "-n", "istio-ingress")
    k("delete", "-k", "istio/legacy-ingress-gateway")


def kustomize():
    for variant in ("prod", "dev", "stg"):
        k("apply", "-k", "kustomize/" + variant)
        rollout("deployment", variant + "-my-nginx")
        count = j("deployment", variant + "-my-nginx")["spec"]["replicas"]
        assert_that(count == (2 if variant == "prod" else 1), "Wrong " + variant + " replicas")
    for variant in ("prod", "dev", "stg"):
        k("delete", "-k", "kustomize/" + variant)
    version = chart_pins()["prometheus-community/kube-prometheus-stack"]
    run("helm", "upgrade", "prometheus", "prometheus-community/kube-prometheus-stack",
        "--version", version, "-n", "monitoring", "--reuse-values", "--set",
        "prometheus.prometheusSpec.retention=7d")
    assert_that(j("prometheus", "prometheus-kube-prometheus-prometheus", "monitoring")
                ["spec"]["retention"] == "7d", "Helm upgrade retention was not applied")


def gatekeeper():
    run("helm", "repo", "add", "gatekeeper", "https://open-policy-agent.github.io/gatekeeper/charts")
    run("helm", "install", "gatekeeper/gatekeeper", "--name-template=gatekeeper", "--namespace",
        "gatekeeper-system", "--create-namespace", "--version", chart_pins()["gatekeeper/gatekeeper"])
    rollout("deployment", "gatekeeper-controller-manager", "gatekeeper-system")
    apply("opa-gatekeeper/k8srequiredlabels-constraint-template.yaml")
    apply("opa-gatekeeper/pods-in-default-must-have-owner.yaml")
    def denied():
        return k("apply", "--dry-run=server", "-f", "probe-test-app/probe-test-app-pod.yaml",
                 check=False)
    wait_for("Gatekeeper rejects invalid pod", lambda: "missing required label" in denied().stderr)
    apply("opa-gatekeeper/probe-test-app-pod.yaml")
    wait_pod("probe-test-app")
    k("delete", "constraint", "pods-in-default-must-have-owner")
    k("delete", "pod", "probe-test-app")


def argocd():
    run("helm", "repo", "add", "argo-helm", "https://argoproj.github.io/argo-helm")
    run("helm", "install", "argo-cd", "argo-helm/argo-cd", "--namespace", "argocd",
        "--create-namespace", "--version", chart_pins()["argo-helm/argo-cd"])
    rollout("deployment", "argo-cd-argocd-server", "argocd")
    assert_that(ko("get", "secret", "argocd-initial-admin-secret", "-n", "argocd",
                   "-o", "jsonpath={.data.password}"), "Argo CD password not set")
    k("apply", "-f", "argocd/probe-test-app.yaml", "-n", "argocd")
    k("apply", "-f", "argocd/argo-rollouts-app.yaml", "-n", "argocd")
    def synced(name):
        data = j("application", name, "argocd")
        return data.get("status", {}).get("sync", {}).get("status") == "Synced" and \
               data.get("status", {}).get("health", {}).get("status") == "Healthy"
    wait_for("Argo CD probe application", lambda: synced("probe-test-app"), 300)
    wait_for("Argo CD rollouts application", lambda: synced("argo-rollouts"), 300)
    rollout("deployment", "probe-test-app")
    k("delete", "deployment", "probe-test-app")
    wait_for("Argo CD restores deployment", lambda: k("get", "deployment", "probe-test-app",
             check=False).returncode == 0, 180)
    rollout("deployment", "probe-test-app")
    k("delete", "application", "probe-test-app", "-n", "argocd")


def rollouts():
    for path in ("bluegreen-service.yaml", "bluegreen-gateway.yaml",
                 "bluegreen-preview-service.yaml", "bluegreen-preview-gateway.yaml",
                 "bluegreen-rollout-manual.yaml"):
        apply("argo-rollouts/" + path)
    wait_for("blue rollout active", lambda: j("rollout", "bluegreen-demo").get("status", {})
             .get("stableRS"), 180)
    http("blue rollout", path="/color", contains="blue")
    apply("argo-rollouts/bluegreen-rollout-manual-green.yaml")
    wait_for("green rollout paused", lambda: j("rollout", "bluegreen-demo").get("status", {})
             .get("phase") == "Paused", 180)
    http("green preview", path="/color", port=81, contains="green")
    k("argo", "rollouts", "promote", "bluegreen-demo")
    wait_for("green rollout promoted", lambda: j("rollout", "bluegreen-demo").get("status", {})
             .get("currentPodHash") == j("rollout", "bluegreen-demo").get("status", {})
             .get("stableRS"), 180)
    http("green rollout", path="/color", contains="green")
    k("argo", "rollouts", "undo", "bluegreen-demo")
    wait_for("blue rollback", lambda: j("rollout", "bluegreen-demo").get("status", {})
             .get("currentPodHash") == j("rollout", "bluegreen-demo").get("status", {})
             .get("stableRS"), 180)
    http("blue rollback", path="/color", contains="blue")
    apply("argo-rollouts/success-rate-analysis.yaml")
    with tempfile.TemporaryDirectory() as tmp:
        with open(Path(tmp) / "dashboard.log", "w") as log:
            process = subprocess.Popen(["kubectl", "argo", "rollouts", "dashboard", "--port", "3100"],
                                       stdout=log, stderr=log)
            try:
                http("Argo Rollouts dashboard", port=3100, contains="Argo Rollouts")
            finally:
                process.terminate()
                process.wait()
    apply("argo-rollouts/bluegreen-rollout-automatic-green.yaml")
    stop = threading.Event()
    def traffic():
        while not stop.is_set():
            for port in (80, 81):
                try:
                    endpoint("", path="/color", port=port)
                except (urllib.error.URLError, TimeoutError):
                    pass
            stop.wait(0.2)
    thread = threading.Thread(target=traffic, daemon=True)
    thread.start()
    try:
        wait_for("automatic rollout running", lambda: j("rollout", "bluegreen-demo").get("status", {})
                 .get("phase") == "Progressing", 180)
        wait_for("automatic analysis complete", lambda: j("rollout", "bluegreen-demo").get("status", {})
                 .get("phase") == "Healthy", 240)
        data = json.loads(ko("get", "analysisrun", "-o", "json"))
        assert_that(sum(item.get("status", {}).get("phase") == "Successful"
                        for item in data["items"]) >= 2, "Pre/post-promotion analyses did not pass")
        http("automatic green rollout", path="/color", contains="green")
    finally:
        stop.set()
        thread.join()


def security():
    pod_yaml = {
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": "verify-node-access"},
        "spec": {"hostPID": True, "hostNetwork": True, "restartPolicy": "Never",
                 "containers": [{"name": "nsenter", "image": "mirror.gcr.io/debian:trixie",
                                 "command": ["nsenter", "--all", "--target=1", "--", "id", "-u"],
                                 "securityContext": {"privileged": True}}]}}
    def submit():
        result = subprocess.run(["kubectl", "create", "-f", "-"], input=json.dumps(pod_yaml),
                                text=True, capture_output=True)
        return result
    assert_that(submit().returncode == 0, "Privileged pod denied")
    k("wait", "--for=jsonpath={.status.phase}=Succeeded", "pod/verify-node-access",
      "--timeout=120s")
    assert_that(ko("logs", "verify-node-access") == "0", "Did not execute as node root")
    k("delete", "pod", "verify-node-access")
    k("label", "namespace", "default", "pod-security.kubernetes.io/enforce=baseline",
      "--overwrite")
    try:
        denied = submit()
        assert_that(denied.returncode != 0 and "PodSecurity" in denied.stderr,
                    "Baseline did not reject privileged pod")
    finally:
        k("label", "namespace", "default", "pod-security.kubernetes.io/enforce-")


PHASES = {"workloads": workloads, "monitoring": monitoring, "hpa": hpa, "limits": limits, "keda": keda,
          "rbac": rbac, "ingress": ingress, "istio": istio, "kustomize": kustomize,
          "gatekeeper": gatekeeper, "argocd": argocd, "rollouts": rollouts,
          "security": security}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", nargs="?", default="static",
                        choices=["static", "all"] + list(PHASES))
    parser.add_argument("--charts", action="store_true", help="verify Helm pins exist (requires repos)")
    parser.add_argument("--images", action="store_true", help="verify linux/amd64 and linux/arm64 images")
    args = parser.parse_args()
    if args.phase == "static":
        phases = {"static": lambda: static(args)}
    else:
        if args.phase != "all" and (args.charts or args.images):
            parser.error("--charts and --images apply to static")
        context = output("kubectl", "config", "current-context")
        if context != "docker-desktop":
            parser.error("Refusing to modify non-disposable context: " + context)
        phases = PHASES if args.phase == "all" else {args.phase: PHASES[args.phase]}
    failures = []
    for name, phase in phases.items():
        print("== " + name + " ==", flush=True)
        try:
            phase()
            print("PASS " + name, flush=True)
        except (Failure, KeyError, ValueError) as exc:
            print("FAIL " + name + ": " + str(exc), file=sys.stderr, flush=True)
            failures.append(name)
            if args.phase != "all":
                break
    return bool(failures)


if __name__ == "__main__":
    sys.exit(main())
