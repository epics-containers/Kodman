import base64
import io
import json
import logging
import os
import ssl
import sys
import tarfile
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from kubernetes import client, config
from kubernetes.client.models.core_v1_event_list import CoreV1EventList
from kubernetes.client.models.v1_pod import V1Pod
from kubernetes.client.models.v1_pod_list import V1PodList
from kubernetes.client.rest import ApiException
from kubernetes.config import kube_config
from kubernetes.stream import stream
from urllib3 import HTTPResponse
from urllib3.util.ssl_ import create_urllib3_context

# How long run() waits for a pod to become ready (init container started,
# then phase leaving Pending) before giving up. Comfortably longer than a
# slow image pull (minutes, not seconds) but far short of a CI job's
# hour-scale budget, so one stuck pod fails its own step instead of silently
# consuming the whole job (reports/b01-pipeline-hang.md).
DEFAULT_RUN_TIMEOUT_SECONDS = 600


@dataclass(frozen=True)
class RunOptions:
    image: str
    command: list[str] = field(default_factory=lambda: [])
    args: list[str] = field(default_factory=lambda: [])
    volumes: list[str] = field(default_factory=lambda: [])
    service_account: str = field(default_factory=lambda: "")
    cpus: str = field(default_factory=lambda: "")
    env: dict[str, str] = field(default_factory=dict)
    timeout: float = DEFAULT_RUN_TIMEOUT_SECONDS

    def __hash__(self):
        hash_candidates = (
            self.image,
            self.command,
            self.args,
            self.volumes,
            time.time(),  # Add timestamp
        )

        to_hash = []
        for item in hash_candidates:
            if not item:  # Skip unhashable falsy items
                pass
            elif type(item) is list:  # Make hashable
                to_hash.append(tuple(item))
            else:
                to_hash.append(item)

        _hash = hash(tuple(to_hash))
        _hash += sys.maxsize + 1  # Ensure always positive
        return _hash


@dataclass(frozen=True)
class DeleteOptions:
    name: str


@dataclass(frozen=True)
class SweepOptions:
    ttl_seconds: int


INIT_CONTAINER_NAME = "wait-for-signal"

# Marks every pod kodman creates, so a later run can find the ones an earlier
# run left behind. Pods made before this label existed are invisible to the
# sweep and have to be deleted by hand.
MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "kodman"
MANAGED_BY_SELECTOR = f"{MANAGED_BY_LABEL}={MANAGED_BY_VALUE}"

# Phases in which a pod is finished with: nothing is running, nothing will run
# again (restartPolicy is Never), and no kodman is still attached to its logs.
# Anything else may belong to a run happening right now, so is never touched.
TERMINAL_PHASES = ("Succeeded", "Failed")

# How long a finished pod is kept for post-mortem inspection before the next
# run reaps it. Without --rm a pod otherwise lives forever: a bare Pod has no
# equivalent of a Job's ttlSecondsAfterFinished.
DEFAULT_POD_TTL_SECONDS = 3600

# How often a repeated "still waiting" message is allowed to log again while
# polling for pod readiness. Without this, the per-second poll loop would
# print a line every second for the whole timeout window - visible, but a
# CI log flooded with a thousand near-identical lines is no more readable
# than one that is silent.
RUN_LOG_HEARTBEAT_SECONDS = 10

# Where the init container stages a single-file volume. The workload mounts
# the file out of here with subPath, so this path only ever exists in the
# init container.
FILE_STAGING_DIR = Path("/kodman-volumes")


# docker's bind-mount options that make no sense for a copy into an emptyDir:
# SELinux relabelling (the copy is labelled by the pod) and mount propagation
# (nothing on the host is mounted), and Docker Desktop's file-sharing
# consistency modes (consistent, cached, delegated), which docker on Linux
# also accepts as no-ops and which are common in scripts written on macOS.
# Accepted, as docker accepts them, so that a command line written for docker
# still runs.
IGNORED_VOLUME_OPTIONS = frozenset(
    (
        *("z", "Z"),
        *("shared", "rshared", "slave", "rslave", "private", "rprivate"),
        *("consistent", "cached", "delegated"),
    )
)


def parse_volume_options(options: str) -> bool:
    """Check the options field of ``-v src:dst:options`` and return read_only.

    ``ro`` and ``rw`` are honoured on the workload container. The options in
    ``IGNORED_VOLUME_OPTIONS`` are accepted and ignored. Anything else is an
    error rather than silently dropped.
    """
    read_only = False
    for option in filter(None, options.split(",")):
        if option == "ro":
            read_only = True
        elif option == "rw":
            read_only = False
        elif option not in IGNORED_VOLUME_OPTIONS:
            raise ValueError(f"Unsupported volume option: {option}")
    return read_only


def build_pod_manifest(
    options: RunOptions, log: logging.Logger
) -> tuple[str, dict[str, Any], list[dict[str, Path]]]:
    """Build the one-shot pod manifest for a ``kodman run``.

    Returns ``(unique_pod_name, pod_manifest, volumes)`` where ``volumes`` is
    the cache of ``{"src", "dst"}`` mappings the caller later streams into the
    init container with :func:`cp_k8s`. ``dst`` is the path *inside the init
    container*, which for a single file is its staging path under
    :data:`FILE_STAGING_DIR` rather than the path the workload sees.

    The pod is labelled ``app.kubernetes.io/managed-by=kodman`` so that
    :meth:`Backend.sweep` can find and reap it once it is finished with.

    ``restartPolicy`` is forced to ``"Never"``. kodman pods are run-to-completion
    (docker-``run`` style), but the Pod default is ``restartPolicy=Always``, so a
    failed launch would be restarted indefinitely by the kubelet — a
    CrashLoopBackOff that boot-loops and spams alerts.
    """
    unique_pod_name = f"kodman-run-{hash(options)}"
    pod_manifest: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": unique_pod_name,
            "labels": {MANAGED_BY_LABEL: MANAGED_BY_VALUE},
        },
        "spec": {
            "restartPolicy": "Never",
            "initContainers": [
                {
                    "name": INIT_CONTAINER_NAME,
                    "image": "busybox",
                    "command": [
                        "sh",
                        "-c",
                        "until [ -f /tmp/trigger ];"
                        'do echo "Waiting for trigger...";'
                        "sleep 1;"
                        "done;"
                        'echo "Trigger file found!"',
                    ],
                    "volumeMounts": [],
                },
            ],
            "containers": [
                {
                    "image": options.image,
                    "name": "kodman-exec",
                    "volumeMounts": [],
                }
            ],
            "volumes": [],
        },
    }

    if options.command:
        container = pod_manifest["spec"]["containers"][0]
        container["command"] = options.command

    if options.args:
        pod_manifest["spec"]["containers"][0]["args"] = options.args

    if options.env:
        pod_manifest["spec"]["containers"][0]["env"] = [
            {"name": name, "value": value} for name, value in options.env.items()
        ]

    if options.service_account:
        log.debug(f"Using serviceAccountNam: '{options.service_account}'")
        pod_manifest["spec"]["serviceAccountName"] = options.service_account

    if options.cpus:
        # docker's --cpus is a ceiling on how much CPU the container may use,
        # which k8s spells limits.cpu. Requesting the same amount rather than
        # leaving the request to a LimitRange default keeps the pod off the
        # throttle for work it has been promised, and makes it cost the
        # cluster what it can actually use.
        log.debug(f"Requesting cpu: '{options.cpus}'")
        pod_manifest["spec"]["containers"][0]["resources"] = {
            "requests": {"cpu": options.cpus},
            "limits": {"cpu": options.cpus},
        }

    volumes: list[dict[str, Path]] = []
    if options.volumes:
        for i, options_volume in enumerate(options.volumes):
            process = options_volume.split(":")
            if len(process) > 3:
                raise ValueError(f"Invalid volume specification: {options_volume}")
            src = Path(process[0]).resolve()
            if not src.exists():
                raise FileNotFoundError(f"{src} does not exist")
            dst = src  # In case no dst, set same as src
            try:
                dst = Path(process[1])
            except IndexError:
                pass
            read_only = parse_volume_options(process[2] if len(process) > 2 else "")
            if not dst.is_absolute():
                raise ValueError("Destination path must be absolute")
            if dst == Path("/"):
                # docker rejects this too; a file would have no name to
                # stage under and a directory would mount over the root.
                raise ValueError("Destination path must not be '/'")
            log.info(f"Mount: {src} to {dst}")
            volume_name = f"shared-data-{i}"
            workload_mount: dict[str, Any] = {
                "name": volume_name,
                "mountPath": str(dst),
            }
            if src.is_dir():
                log.debug(f"Volume target {src} is a directory")
                # The whole emptyDir is the directory, so both containers
                # mount it at the destination.
                init_mount_path = dst
                copy_dst = dst
            else:
                log.debug(f"Volume target {src} is a file")
                # A file is staged in the emptyDir and the workload mounts it
                # with subPath, so only the file appears at the destination.
                # Mounting the emptyDir at the file's parent instead would
                # hide everything else the image has in that directory, and
                # any readOnly would cover the whole directory rather than
                # the file.
                init_mount_path = FILE_STAGING_DIR / volume_name
                copy_dst = init_mount_path / dst.name
                workload_mount["subPath"] = dst.name

            volumes.append({"src": src, "dst": copy_dst})  # cache for later

            pod_manifest["spec"]["initContainers"][0]["volumeMounts"].append(
                {"name": volume_name, "mountPath": str(init_mount_path)}
            )
            # The init container copies the data in, so only the workload's
            # own mount can be read-only.
            if read_only:
                workload_mount["readOnly"] = True
            pod_manifest["spec"]["containers"][0]["volumeMounts"].append(workload_mount)
            pod_manifest["spec"]["volumes"].append(
                {
                    "name": volume_name,
                    "emptyDir": {},
                }
            )

    return unique_pod_name, pod_manifest, volumes


def _iter_log_lines(resp):
    """Yield decoded log lines from a streamed (``_preload_content=False``)
    read_namespaced_pod_log response.

    Mirrors the newline-splitting behaviour of kubernetes.watch's internal
    iterator so output matches the previous Watch-based implementation, while
    sidestepping the version-fragile follow/watch argument detection (issue
    #51).
    """
    buffer = bytearray()
    for segment in resp.stream(amt=None, decode_content=False):
        if isinstance(segment, str):
            segment = segment.encode("utf-8")
        buffer.extend(segment)

        next_newline = buffer.find(b"\n")
        while next_newline != -1:
            line = buffer[:next_newline].decode("utf-8", errors="replace")
            del buffer[: next_newline + 1]
            yield line
            next_newline = buffer.find(b"\n")

    if buffer:  # Trailing data with no final newline
        yield buffer.decode("utf-8", errors="replace")


def cp_k8s(
    kube_conn: client.CoreV1Api,
    namespace: str,
    pod_name: str,
    container: str,
    source_path: Path,
    dest_path: Path,
    log: logging.Logger,
):
    log.info(f"Transferring {source_path} to {dest_path}")
    buf = io.BytesIO()

    log.debug(f"Compressing {source_path}")
    with tarfile.open(fileobj=buf, mode="w:tar") as tar:  # To compress set 'w:gz'
        tar.add(source_path, arcname=dest_path)
    buf.seek(0)
    compressed_size = buf.getbuffer().nbytes
    log.debug(f"Compressed to {compressed_size} bytes")

    exec_command = ["tar", "xvf", "-", "-C", "/"]  # To decompress set 'xzvf'
    resp = stream(
        kube_conn.connect_get_namespaced_pod_exec,
        pod_name,
        namespace,
        container=container,
        command=exec_command,
        stderr=True,
        stdin=True,
        stdout=True,
        tty=False,
        _preload_content=False,
    )

    chunk_size = 10 * 1024 * 1024
    steps = -(compressed_size // -chunk_size)  # Ceiling division
    log.debug(f"Transferring {steps} chunks")
    counter = 0
    while resp.is_open():
        resp.update(timeout=1)
        if read := buf.read(chunk_size):
            resp.write_stdin(read)
        else:
            log.debug("Empty buffer")
            break
        log.info(f"Transfer {counter * 100 // steps}% completed")
        counter += 1
    resp.close()
    log.info("Transfer done")


def relax_x509_strict(api_client: client.ApiClient) -> None:
    """Accept cluster CA certificates that strict X.509 checks reject.

    Python 3.13 made ``VERIFY_X509_STRICT`` a default verification flag, and
    urllib3 2.4.0 adopted it. Many Kubernetes clusters have a root CA without
    the Authority Key Identifier extension, which strict mode rejects with
    ``CERTIFICATE_VERIFY_FAILED: Missing Authority Key Identifier``. kubectl
    accepts these certificates. See kubernetes-client/python#2394 and
    epics-containers/ioc-template#79.

    Only the strict flag is cleared. The certificate chain and host name are
    still verified. Clients with TLS verification disabled are left unchanged.

    Args:
        api_client: The client whose connection pools should use the context.
    """
    if not api_client.configuration.verify_ssl:
        return
    context = create_urllib3_context()
    context.verify_flags &= ~ssl.VERIFY_X509_STRICT
    api_client.rest_client.pool_manager.connection_pool_kw["ssl_context"] = context


def get_kube_config_context(name: str | None = None) -> dict[str, str]:
    """Return the cluster, user and namespace of a kubeconfig context.

    Args:
        name: the context to describe, or None for the current context.
    """
    if name:
        # Read the merged kubeconfig directly: list_kube_config_contexts()
        # requires a current-context, which kubectl --context does not.
        merger = kube_config.KubeConfigMerger(kube_config.KUBE_CONFIG_DEFAULT_LOCATION)
        merged = cast(dict[str, Any], cast(Any, merger.config).value)
        selected = next(c.value for c in merged["contexts"] if c["name"] == name)
    else:
        _, selected = cast(
            tuple[list[dict[str, Any]], dict[str, Any]],
            config.list_kube_config_contexts(),
        )
    context = dict(selected["context"])
    # kubectl treats a context without a namespace as the "default" namespace.
    context.setdefault("namespace", "default")
    return context


SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _token_subject(token: str) -> str | None:
    """Return the ``sub`` claim of a service account JWT, without verifying it.

    Only used to name the user in debug output; the API server does the
    verification.
    """
    try:
        payload = token.split(".")[1]
        claims = json.loads(
            base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))
        )
        return claims.get("sub")
    except (IndexError, ValueError, AttributeError):
        return None


def get_incluster_context(sa_dir: Path = SERVICE_ACCOUNT_DIR) -> dict[str, str]:
    """Describe the in-cluster context the way a kubeconfig context would.

    The namespace is the one the service account lives in. The cluster is the
    API server address kubernetes injects into every pod, and the user is the
    service account's identity (``system:serviceaccount:<ns>:<name>``) taken
    from its token.
    """
    context = {"namespace": (sa_dir / "namespace").read_text().strip()}
    host = os.getenv("KUBERNETES_SERVICE_HOST")
    port = os.getenv("KUBERNETES_SERVICE_PORT")
    if host and port:
        # Bracket IPv6 addresses the way the kubernetes client does.
        context["cluster"] = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    else:
        context["cluster"] = "in-cluster"
    try:
        subject = _token_subject((sa_dir / "token").read_text().strip())
    except OSError:
        subject = None
    context["user"] = subject or "in-cluster service account"
    return context


class PodNotReadyError(TimeoutError):
    """A pod did not become ready to run within its timeout.

    Raised by :meth:`Backend.run` instead of polling the Kubernetes API
    forever: with no client-side bound, a pod that never schedules or never
    leaves ``Pending`` (and never produces a Warning Event - an ordinary
    stalled image pull does not) used to block ``run()`` until an external
    deadline killed the whole process (reports/b01-pipeline-hang.md).
    """


class Backend:
    def __init__(self, log):
        self.return_code = 0
        # Name of the pod created by the most recent run(). Set as early as
        # possible so callers can still clean up (e.g. `--rm`) when run()
        # raises part way through.
        self.pod_name = ""
        self._log = log
        self._polling_freq = 1
        self._grace_period = 2  # Is this too aggressive?
        self._delete_timeout: float = 60

    def _warn(self, message: str):
        """Report something the user needs to see whatever the log level.

        Outside debug mode the log handler paints the rich status line, which
        is transient - a warning sent only there is a warning nobody ever
        reads. Cleanup that quietly fails looks exactly like cleanup that
        worked, so these go to stderr as well.
        """
        self._log.warning(message)
        print(message, file=sys.stderr)

    def connect(self, context: str | None = None, namespace: str | None = None):
        """Load credentials and select the context and namespace to run in.

        Args:
            context: kubeconfig context to use instead of the current one.
            namespace: namespace to use instead of the context's (or, in
                cluster, the service account's) namespace.
        """
        # Load config for user/serviceaccount
        # https://github.com/kubernetes-client/python/issues/1005
        try:
            self._log.info(
                "Loading kube config for user interaction from outside of cluster"
            )
            config.load_kube_config(context=context)
            self._log.info("Loaded kube config successfully")
            self._context = get_kube_config_context(context)
        except config.config_exception.ConfigException:
            if context:
                # A named context only exists in a kubeconfig: falling back to
                # the service account would silently run somewhere else.
                raise
            self._log.info("Failed to load kube config, trying in-cluster config")
            config.load_incluster_config()
            self._log.info("Loaded in-cluster config successfully")
            self._context = get_incluster_context()

        if namespace:
            self._context["namespace"] = namespace

        self._client = client.CoreV1Api()
        relax_x509_strict(self._client.api_client)
        self._log.debug("The current context is:")
        self._log.debug(f"  Cluster: {self._context['cluster']}")
        self._log.debug(f"  Namespace: {self._context['namespace']}")
        self._log.debug(f"  User: {self._context['user']}")

    def sweep(self, options: SweepOptions) -> list[str]:
        """Delete finished kodman pods left behind by earlier runs.

        A pod outlives the kodman that created it whenever ``--rm`` was not
        given, or the client was killed before it could clean up. Nothing in
        Kubernetes collects a bare Pod, so they accumulate in the namespace
        until somebody notices. Each run therefore reaps the leftovers of the
        runs before it.

        Only pods in a terminal phase older than ``ttl_seconds`` are removed:
        a Pending or Running pod may belong to a kodman running right now.
        A negative ttl disables the sweep. Returns the names deleted.

        Failure here is never fatal - a namespace we cannot list or delete in
        is a reason to warn and get on with the run, not to abandon it.
        """
        if options.ttl_seconds < 0:
            self._log.debug("Pod sweep disabled")
            return []

        namespace = self._context["namespace"]
        try:
            pod_list = self._client.list_namespaced_pod(
                namespace=namespace,
                label_selector=MANAGED_BY_SELECTOR,
            )
        except ApiException as e:
            self._warn(f"Could not list pods to sweep: {e}")
            return []
        if not isinstance(pod_list, V1PodList):  # Runtime type checking
            # Warn rather than raise: a client whose response type moved under
            # us must not take down every run, which is how the pod log stream
            # broke on kubernetes 36.x (issue #51).
            self._warn(f"Unexpected response type to sweep: {type(pod_list)}")
            return []

        now = datetime.now(UTC)
        deleted = []
        for pod in pod_list.items or []:
            name = pod.metadata.name if pod.metadata else None
            phase = pod.status.phase if pod.status else None
            if not name or phase not in TERMINAL_PHASES:
                continue

            created = pod.metadata.creation_timestamp
            age = (now - created).total_seconds() if created else 0
            if age < options.ttl_seconds:
                self._log.debug(f"Keeping {name}: {phase} for only {age:.0f}s")
                continue

            self._log.info(f"Sweeping {name}: {phase} for {age:.0f}s")
            try:
                self._client.delete_namespaced_pod(
                    name=name,
                    namespace=namespace,
                    grace_period_seconds=self._grace_period,
                )
                deleted.append(name)
            except ApiException as e:
                if e.status != 404:  # Somebody else got there first
                    self._warn(f"Could not sweep pod {name}: {e}")

        if deleted:
            self._log.info(f"Swept {len(deleted)} finished pod(s)")
        return deleted

    def run(self, options: RunOptions) -> str:
        namespace = self._context["namespace"]
        unique_pod_name, pod_manifest, volumes = build_pod_manifest(options, self._log)
        init_container_name = INIT_CONTAINER_NAME
        # Record the name immediately so a failed run() is still cleanable.
        self.pod_name = unique_pod_name

        self._log.debug(f"Pod manifest = {pod_manifest}")

        # Schedule pod and block until ready. One deadline covers both this
        # wait and the Pending-phase wait below: together they are "the pod
        # becoming ready to run", not two independent budgets.
        self._log.info(f"Creating pod: {unique_pod_name}")
        self._client.create_namespaced_pod(body=pod_manifest, namespace=namespace)
        ready_deadline = time.monotonic() + options.timeout
        last_heartbeat = time.monotonic() - RUN_LOG_HEARTBEAT_SECONDS
        while True:
            if time.monotonic() > ready_deadline:
                raise PodNotReadyError(
                    f"Pod {unique_pod_name} did not become ready within "
                    f"{options.timeout:.0f}s: its init container never "
                    "started"
                )
            read_resp = self._client.read_namespaced_pod(
                name=unique_pod_name, namespace=namespace
            )
            # Runtime type checking
            if isinstance(read_resp, V1Pod):
                if not read_resp.status:
                    raise ValueError("Empty pod status")
                if read_resp.status.init_container_statuses:
                    init_status = read_resp.status.init_container_statuses[0]
                    if init_status.state.running:
                        self._log.info("Init container is running")
                        break
            else:
                raise TypeError("Unexpected response type")

            now = time.monotonic()
            if now - last_heartbeat >= RUN_LOG_HEARTBEAT_SECONDS:
                self._log.info("Awaiting init container...")
                last_heartbeat = now
            time.sleep(1 / self._polling_freq)

        # Fill volumes
        for volume in volumes:
            cp_k8s(
                self._client,
                namespace,
                unique_pod_name,
                init_container_name,
                volume["src"],
                volume["dst"],
                log=self._log,
            )

        # Start execution
        self._log.info("Execution start")
        exec_command = [
            "/bin/sh",
            "-c",
            "touch /tmp/trigger",
        ]
        _ = stream(
            self._client.connect_get_namespaced_pod_exec,
            unique_pod_name,
            namespace,
            container=init_container_name,
            command=exec_command,
            stderr=True,
            stdin=False,
            stdout=True,
            tty=False,
        )

        while True:
            if time.monotonic() > ready_deadline:
                raise PodNotReadyError(
                    f"Pod {unique_pod_name} did not become ready within "
                    f"{options.timeout:.0f}s: its phase never left Pending"
                )
            read_resp = self._client.read_namespaced_pod(
                name=unique_pod_name, namespace=namespace
            )
            if isinstance(read_resp, V1Pod):  # Runtime type checking
                if not read_resp.status:
                    raise ValueError("Empty pod status")
                elif read_resp.status.phase != "Pending":
                    self._log.info(f"Pod status: {read_resp.status.phase}")
                    break
                now = time.monotonic()
                if now - last_heartbeat >= RUN_LOG_HEARTBEAT_SECONDS:
                    self._log.info(f"Pod status: {read_resp.status.phase}")
                    last_heartbeat = now
                time.sleep(1 / self._polling_freq)
                events = self._client.list_namespaced_event(
                    namespace=namespace,
                    field_selector=f"involvedObject.name={unique_pod_name}",
                )
                if not isinstance(events, CoreV1EventList):  # Runtime type checking
                    raise TypeError("Unexpected response type")
                for event in events.items or []:
                    if event.type == "Warning":
                        self.return_code = 1
                        reason = event.type
                        message = event.message
                        self._log.debug(f"{reason}: {message}")
                        print(message, file=sys.stderr)
                        return unique_pod_name
            else:
                raise TypeError("Unexpected response type")

        # Attach to pod logging.
        #
        # We deliberately do not use kubernetes.watch.Watch here. Watch.stream
        # inspects the API method's docstring to decide whether to pass
        # follow=True or watch=True, and as of the kubernetes 36.x client the
        # docstring format for read_namespaced_pod_log changed so that
        # detection fails and an invalid watch=True is sent, raising
        # ApiTypeError (see issue #51). Streaming the log directly avoids that
        # fragility entirely.
        self._log.info("Try attach to pod logs")
        # With _preload_content=False the client returns the raw urllib3
        # response, but the generated stubs still type it as the deserialized
        # body, so narrow it here.
        resp = cast(
            HTTPResponse,
            self._client.read_namespaced_pod_log(
                name=unique_pod_name,
                namespace=namespace,
                follow=True,
                _preload_content=False,
            ),
        )
        try:
            for line in _iter_log_lines(resp):
                print(line)
        finally:
            resp.close()
            resp.release_conn()
        self._log.info("Execution complete")

        # Check exit codes
        final_pod = self._client.read_namespaced_pod(
            name=unique_pod_name,
            namespace=namespace,
        )
        if isinstance(final_pod, V1Pod):  # Runtime type checking
            if not final_pod.status:
                raise ValueError("Empty pod status")
            container_status = final_pod.status.container_statuses[0]
            while not container_status.state.terminated:
                # Exit early if container didnt even start
                if not container_status.started:
                    self._log.info("Container failed to start")
                    self.return_code = 1
                    reason = container_status.state.waiting.reason
                    message = container_status.state.waiting.message
                    self._log.debug(f"{reason}: {message}")
                    print(message, file=sys.stderr)
                    return unique_pod_name

                self._log.info("Awaiting pod termination...")
                time.sleep(1 / self._polling_freq)
                final_pod = self._client.read_namespaced_pod(
                    name=unique_pod_name,
                    namespace=namespace,
                )
                container_status = final_pod.status.container_statuses[0]  # type: ignore
            self.return_code = container_status.state.terminated.exit_code

        return unique_pod_name

    def delete(self, options: DeleteOptions) -> bool:
        """Delete a pod and wait for it to go, reporting whether it went.

        A cleanup that fails must say so on stderr. Silently swallowing the
        error - which is what this did - makes a --rm that never removes
        anything indistinguishable from one that works, and the pods pile up
        in the namespace with nothing in the CI log to explain why.
        """
        namespace = self._context["namespace"]
        try:
            exists_resp = self._client.read_namespaced_pod(
                name=options.name,
                namespace=namespace,
            )
            self._client.delete_namespaced_pod(
                name=options.name,
                namespace=namespace,
                grace_period_seconds=self._grace_period,
            )
            waited = 0
            while exists_resp:
                self._log.info("Awaiting pod cleanup...")
                try:
                    exists_resp = self._client.read_namespaced_pod(
                        name=options.name,
                        namespace=namespace,
                    )
                    time.sleep(1 / self._polling_freq)
                    # A pod held by a finalizer never 404s, and this used to
                    # spin on it forever, taking the whole run with it.
                    waited += 1 / self._polling_freq
                    if waited >= self._delete_timeout:
                        self._warn(
                            f"Pod {options.name} still present "
                            f"{waited:.0f}s after being deleted"
                        )
                        return False
                except ApiException as e:
                    if e.status == 404:
                        self._log.info(f"Pod {options.name} deleted successfully")
                        return True
                    else:
                        raise e

        except ApiException as e:
            # 403 here means the role can create pods but not delete them, so
            # every --rm has been quietly leaving its pod behind.
            self._warn(f"Could not delete pod {options.name}: {e}")
            return False

        return True
