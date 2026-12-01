"""Views for NetBox vCenter plugin."""

import json
import logging
import re

from dcim.models import Device, MACAddress, Platform
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin, PermissionRequiredMixin
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import models
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.generic import View
from extras.models import CustomField, Tag
from ipam.models import VRF, IPAddress, Prefix
from netaddr import IPNetwork
from tenancy.models import Tenant
from virtualization.models import Cluster, ClusterType, VirtualDisk, VirtualMachine, VMInterface

from .client import connect_and_fetch
from .forms import VCenterConnectForm, VMImportForm

logger = logging.getLogger(__name__)


class PluginPermissionMixin(LoginRequiredMixin, PermissionRequiredMixin):
    """Require an authenticated user holding the given NetBox permission(s)."""

    permission_required = "virtualization.view_virtualmachine"


def normalize_name(name: str, mode: str = "exact", pattern: str = None) -> str:
    """
    Normalize a VM name for matching based on the configured mode.

    Args:
        name: The VM name to normalize
        mode: Match mode - "exact", "hostname", or "regex"
        pattern: Regex pattern (used when mode is "regex")

    Returns:
        Normalized name for comparison (always lowercase)
    """
    if not name:
        return ""

    name = name.strip()

    if mode == "hostname":
        # Strip domain - everything after first dot
        name = name.split(".")[0]
    elif mode == "regex" and pattern:
        try:
            match = re.match(pattern, name, re.IGNORECASE)
            if match and match.groups():
                name = match.group(1)
        except re.error:
            logger.warning(f"Invalid regex pattern: {pattern}")

    return name.lower()


def get_name_match_config() -> tuple[str, str]:
    """Get the name matching configuration."""
    config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
    mode = config.get("name_match_mode", "exact")
    pattern = config.get("name_match_pattern", r"^([^.]+)")
    return mode, pattern


def get_import_config() -> dict:
    """Get the import/sync configuration settings."""
    config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
    return {
        "normalize_name": config.get("normalize_imported_name", True),
        "default_tag": config.get("default_tag", ""),
        "default_role": config.get("default_role", ""),
        "default_platform": config.get("default_platform", ""),
        "default_vrf": config.get("default_vrf", ""),
        "default_tenant": config.get("default_tenant", ""),
        "platform_mappings": config.get("platform_mappings", []),
        "guest_os_custom_field": config.get("guest_os_custom_field", ""),
        "sync_vm_notes": config.get("sync_vm_notes", False),
        "sync_cluster": config.get("sync_cluster", False),
        "auto_create_clusters": config.get("auto_create_clusters", False),
        "auto_create_cluster_type": config.get("auto_create_cluster_type", ""),
    }


def get_default_vrf_and_tenant(import_config: dict) -> tuple:
    """Look up the configured default VRF and tenant (None if unset or missing)."""
    default_vrf = None
    default_tenant = None

    vrf_name = import_config.get("default_vrf")
    if vrf_name:
        try:
            default_vrf = VRF.objects.get(name=vrf_name)
        except VRF.DoesNotExist:
            logger.warning(f"Default VRF '{vrf_name}' not found in NetBox")
        except VRF.MultipleObjectsReturned:
            logger.warning(f"Multiple VRFs named '{vrf_name}' found in NetBox; skipping VRF scoping")

    tenant_slug = import_config.get("default_tenant")
    if tenant_slug:
        try:
            default_tenant = Tenant.objects.get(slug=tenant_slug)
        except Tenant.DoesNotExist:
            logger.warning(f"Default tenant '{tenant_slug}' not found in NetBox")

    return default_vrf, default_tenant


def get_guest_os_custom_field(import_config: dict) -> str | None:
    """
    Return the configured guest OS custom field name if it exists on VirtualMachine.

    Returns None (and logs a warning) when the setting points to a custom field
    that doesn't exist, since writing an unknown key would fail full_clean().
    """
    cf_name = import_config.get("guest_os_custom_field")
    if not cf_name:
        return None
    vm_ct = ContentType.objects.get_for_model(VirtualMachine)
    if not CustomField.objects.filter(name=cf_name, object_types=vm_ct).exists():
        logger.warning(f"guest_os_custom_field '{cf_name}' is not a Virtual Machine custom field in NetBox")
        return None
    return cf_name


def apply_guest_os(vm: VirtualMachine, guest_os: str, cf_name: str | None) -> None:
    """Write the vCenter guest OS into the configured custom field, if enabled."""
    if cf_name and guest_os:
        vm.custom_field_data[cf_name] = guest_os


def netbox_primary_ip_hosts(vm: VirtualMachine) -> set:
    """Host addresses (no mask) of a NetBox VM's primary IPv4/IPv6."""
    hosts = set()
    for ip in (vm.primary_ip4, vm.primary_ip6):
        if ip:
            hosts.add(str(ip.address.ip))
    return hosts


def primary_ip_differs(vc_vm: dict, nb_vm: VirtualMachine) -> bool:
    """True if vCenter reports a primary IP that isn't the NetBox VM's primary IP."""
    vc_ip = vc_vm.get("primary_ip")
    if not vc_ip or vc_ip.startswith("fe80:"):
        return False
    return vc_ip not in netbox_primary_ip_hosts(nb_vm)


def notes_differ(vc_vm: dict, nb_vm: VirtualMachine) -> bool:
    """True if the vCenter VM has Notes that don't match the NetBox VM's comments."""
    notes = (vc_vm.get("notes") or "").strip()
    return bool(notes) and notes != (nb_vm.comments or "").strip()


def vcenter_cluster_name(vc_vm: dict) -> str | None:
    """
    The NetBox cluster name a vCenter VM belongs in, taken as-is from vCenter:
    its vSphere cluster, or its ESXi host's name when that host isn't in a
    cluster (a standalone host is its own single-host compute resource).
    """
    return vc_vm.get("cluster") or vc_vm.get("host") or None


def cluster_differs(vc_vm: dict, nb_vm: VirtualMachine) -> bool:
    """True if vCenter places the VM in a different cluster than NetBox does."""
    target = vcenter_cluster_name(vc_vm)
    if not target:
        return False
    current = nb_vm.cluster.name if nb_vm.cluster_id else None
    return target != current


def get_vm_differences(
    vc_vm: dict, nb_vm: VirtualMachine, sync_notes: bool = False, sync_cluster: bool = False
) -> dict:
    """
    Per-field differences between a vCenter VM and its matching NetBox VM.

    Notes are only compared when sync_notes is enabled, so existing NetBox
    comments aren't flagged (or overwritten) unless the user opted in. The
    cluster is likewise only compared when sync_cluster is enabled.
    """
    return {
        "vcpus": vc_vm.get("vcpus") != nb_vm.vcpus,
        "memory": vc_vm.get("memory_mb") != nb_vm.memory,
        "disk": vc_vm.get("disk_mb") != nb_vm.disk,
        "primary_ip": primary_ip_differs(vc_vm, nb_vm),
        "notes": sync_notes and notes_differ(vc_vm, nb_vm),
        "cluster": sync_cluster and cluster_differs(vc_vm, nb_vm),
    }


class ClusterResolver:
    """
    Look up the NetBox cluster named by vCenter for a VM (see vcenter_cluster_name),
    creating it when auto_create_clusters is enabled. Results are cached per batch.

    A created cluster gets the ClusterType whose slug is auto_create_cluster_type
    and no scope, so it never conflicts with the sites already set on its VMs.
    """

    def __init__(self, import_config: dict):
        self.auto_create = import_config["auto_create_clusters"]
        self.cluster_type_slug = import_config["auto_create_cluster_type"]
        self._cache = {}
        self._cluster_type = None
        self._cluster_type_loaded = False
        self.created = []
        self.unmatched = set()

    def _get_cluster_type(self):
        if not self._cluster_type_loaded:
            self._cluster_type_loaded = True
            if not self.cluster_type_slug:
                logger.warning("auto_create_clusters is enabled but auto_create_cluster_type is not set")
            else:
                self._cluster_type = ClusterType.objects.filter(slug=self.cluster_type_slug).first()
                if self._cluster_type is None:
                    logger.warning(f"Cluster type '{self.cluster_type_slug}' not found in NetBox")
        return self._cluster_type

    def resolve(self, vc_vm: dict) -> Cluster | None:
        name = vcenter_cluster_name(vc_vm)
        if not name:
            return None
        if name in self._cache:
            return self._cache[name]

        cluster = Cluster.objects.filter(name=name).first()
        if cluster is None and self.auto_create:
            cluster_type = self._get_cluster_type()
            if cluster_type is not None:
                cluster = Cluster(name=name, type=cluster_type)
                cluster.full_clean()
                cluster.save()
                self.created.append(name)
                logger.info(f"Created cluster '{name}' from vCenter")
        if cluster is None:
            self.unmatched.add(name)

        self._cache[name] = cluster
        return cluster

    def move_vm(self, vm: VirtualMachine, vc_vm: dict, cluster: Cluster) -> None:
        """
        Put vm in cluster. NetBox requires a VM's host device to belong to its
        cluster, so the device is set to the NetBox device named after the VM's
        vCenter host when that device is in the cluster, and cleared otherwise
        (the old device no longer reflects where vCenter runs the VM).
        """
        vm.cluster = cluster
        if vm.device_id and vm.device.cluster_id != cluster.pk:
            vm.device = self._host_device(vc_vm.get("host"), cluster)

    def _host_device(self, host: str | None, cluster: Cluster):
        if not host:
            return None
        short = host.split(".")[0]
        return (
            Device.objects.filter(cluster=cluster)
            .filter(models.Q(name__iexact=host) | models.Q(name__iexact=short))
            .first()
        )

    def report(self, request) -> None:
        """Add messages for clusters created and vCenter clusters with no NetBox match."""
        if self.created:
            messages.info(request, f"Created {len(self.created)} cluster(s): {', '.join(sorted(self.created))}")
        if self.unmatched:
            names = sorted(self.unmatched)
            messages.warning(
                request,
                f"No NetBox cluster for {len(names)} vCenter cluster/host name(s), cluster left unchanged: "
                f"{', '.join(names[:5])}",
            )


def get_platform_for_guest_os(guest_os: str, mappings: list) -> Platform | None:
    """
    Match vCenter guest OS to a NetBox platform using configured mappings.

    Args:
        guest_os: The guest OS string from vCenter (e.g., "Microsoft Windows Server 2019 (64-bit)")
        mappings: List of dicts with "pattern" (regex) and "platform" (slug) keys

    Returns:
        Platform object if a match is found and platform exists, None otherwise
    """
    if not guest_os or not mappings:
        return None

    for mapping in mappings:
        pattern = mapping.get("pattern", "")
        platform_slug = mapping.get("platform", "")

        if not pattern or not platform_slug:
            continue

        try:
            if re.search(pattern, guest_os, re.IGNORECASE):
                try:
                    return Platform.objects.get(slug=platform_slug)
                except Platform.DoesNotExist:
                    logger.warning(f"Platform '{platform_slug}' not found for guest OS '{guest_os}'")
                    return None
        except re.error:
            logger.warning(f"Invalid regex pattern in platform_mappings: {pattern}")
            continue

    return None


def get_name_for_import(vm_name: str, normalize: bool, mode: str, pattern: str) -> str:
    """
    Get the name to use when importing a VM.

    Args:
        vm_name: Original vCenter VM name
        normalize: Whether to normalize (strip domain, lowercase)
        mode: Name matching mode for normalization
        pattern: Regex pattern for regex mode

    Returns:
        Name to use in NetBox
    """
    if normalize:
        return normalize_name(vm_name, mode, pattern)
    return vm_name


def build_netbox_name_map(mode: str, pattern: str) -> dict[str, str]:
    """
    Build a mapping of normalized names to original NetBox VM names.

    Returns:
        Dict mapping normalized_name -> original_name
    """
    name_map = {}
    for name in VirtualMachine.objects.values_list("name", flat=True):
        normalized = normalize_name(name, mode, pattern)
        if normalized not in name_map:
            name_map[normalized] = name
    return name_map


def check_vm_exists(vm_name: str, mode: str, pattern: str, netbox_names: set) -> bool:
    """Check if a VM exists in NetBox using the configured matching mode."""
    normalized = normalize_name(vm_name, mode, pattern)
    return normalized in netbox_names


def get_cache_key(server: str) -> str:
    """Generate cache key for a vCenter server."""
    return f"vcenter_vms_{server.replace('.', '_')}"


def get_cached_data(server: str) -> dict:
    """Get cached VM data for a vCenter server."""
    return cache.get(get_cache_key(server))


def get_all_cached_data() -> dict:
    """Get cached data for all configured vCenter servers."""
    config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
    servers = config.get("vcenter_servers", [])

    cached_data = {}
    for server in servers:
        data = get_cached_data(server)
        cached_data[server] = data

    return cached_data


def get_servers_with_credentials() -> list:
    """List configured vCenter servers that have saved credentials."""
    config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
    servers = config.get("vcenter_servers", [])
    credentials = config.get("vcenter_credentials", {})
    return [server for server in servers if credentials.get(server)]


def sync_vm_disks(vm: VirtualMachine, disks: list) -> None:
    """
    Create or update a VM's VirtualDisk objects from vCenter disk data.

    Matches disks by name (e.g. "Hard disk 1"). Disks removed in vCenter
    are left untouched in NetBox rather than deleted.

    Must be called before setting VirtualMachine.disk and full_clean()/save(),
    since NetBox validates the VM's aggregate disk size against the sum of
    its currently saved VirtualDisk records.
    """
    for disk in disks:
        name = disk.get("name")
        size_mb = disk.get("size_mb")
        if not name or size_mb is None:
            continue

        disk_obj, created = VirtualDisk.objects.get_or_create(
            virtual_machine=vm,
            name=name,
            defaults={"size": size_mb},
        )
        if not created and disk_obj.size != size_mb:
            disk_obj.size = size_mb
            disk_obj.save()


def resolve_credentials(server: str, form: VCenterConnectForm) -> tuple:
    """Resolve the username/password to use, falling back to saved config credentials."""
    config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
    stored = config.get("vcenter_credentials", {}).get(server, {})
    username = form.cleaned_data.get("username") or stored.get("username", "")
    password = form.cleaned_data.get("password") or stored.get("password", "")
    return username, password


class VCenterDashboardView(PluginPermissionMixin, View):
    """Main dashboard for viewing and syncing vCenter VMs."""

    template_name = "netbox_vcenter/dashboard.html"

    def get(self, request):
        """Display the dashboard with connection form and cached VMs."""
        form = VCenterConnectForm()
        cached_data = get_all_cached_data()

        # Get the selected server tab (default to first server with data, or first server)
        config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
        servers = config.get("vcenter_servers", [])
        selected_server = request.GET.get("server")

        if not selected_server:
            # Default to "all" if multiple servers have data, otherwise first server with data
            servers_with_data = [s for s in servers if cached_data.get(s)]
            if len(servers_with_data) > 1:
                selected_server = "all"
            elif servers_with_data:
                selected_server = servers_with_data[0]
            elif servers:
                selected_server = servers[0]

        # Get VMs for selected server (or all servers)
        if selected_server == "all":
            # Combine VMs from all servers
            vms = []
            for server in servers:
                server_data = cached_data.get(server)
                if server_data:
                    for vm in server_data.get("vms", []):
                        vm_copy = vm.copy()
                        vm_copy["source_server"] = server
                        vms.append(vm_copy)
        else:
            selected_data = cached_data.get(selected_server) if selected_server else None
            vms = selected_data.get("vms", []) if selected_data else []
            for vm in vms:
                vm["source_server"] = selected_server

        # Sort VMs by name
        vms = sorted(vms, key=lambda x: x.get("name", "").lower())

        # Get name matching config and check which VMs already exist in NetBox
        match_mode, match_pattern = get_name_match_config()
        existing_normalized = {
            normalize_name(name, match_mode, match_pattern)
            for name in VirtualMachine.objects.values_list("name", flat=True)
        }
        for vm in vms:
            vm_normalized = normalize_name(vm.get("name", ""), match_mode, match_pattern)
            vm["exists_in_netbox"] = vm_normalized in existing_normalized

        # Get MFA settings
        mfa_enabled = config.get("mfa_enabled", True)
        mfa_label = config.get("mfa_label", "2FA")
        mfa_message = config.get("mfa_message", "Check your device for an authentication prompt.")

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "servers": servers,
                "servers_with_credentials": get_servers_with_credentials(),
                "cached_data": cached_data,
                "selected_server": selected_server,
                "vms": vms,
                "vm_count": len(vms),
                "mfa_enabled": mfa_enabled,
                "mfa_label": mfa_label,
                "mfa_message": mfa_message,
            },
        )

    def post(self, request):
        """Connect to vCenter and fetch VMs."""
        form = VCenterConnectForm(request.POST)

        if form.is_valid():
            server = form.cleaned_data["server"]
            username, password = resolve_credentials(server, form)
            verify_ssl = form.cleaned_data.get("verify_ssl", False)

            # Connect and fetch VMs
            vms, error = connect_and_fetch(server, username, password, verify_ssl)

            if error:
                messages.error(request, error)
            else:
                # Cache the data (no timeout - persists until manual refresh)
                cache_data = {
                    "vms": vms,
                    "timestamp": timezone.now().isoformat(),
                    "server": server,
                    "count": len(vms),
                }
                cache.set(get_cache_key(server), cache_data, None)
                messages.success(request, f"Successfully synced {len(vms)} VMs from {server}")

            return redirect(f"{request.path}?server={server}")

        # Form invalid
        cached_data = get_all_cached_data()
        config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
        servers = config.get("vcenter_servers", [])

        # Get MFA settings
        mfa_enabled = config.get("mfa_enabled", True)
        mfa_label = config.get("mfa_label", "2FA")
        mfa_message = config.get("mfa_message", "Check your device for an authentication prompt.")

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "servers": servers,
                "servers_with_credentials": get_servers_with_credentials(),
                "cached_data": cached_data,
                "selected_server": servers[0] if servers else None,
                "vms": [],
                "vm_count": 0,
                "mfa_enabled": mfa_enabled,
                "mfa_label": mfa_label,
                "mfa_message": mfa_message,
            },
        )


class VCenterRefreshView(PluginPermissionMixin, View):
    """Clear cached data for a vCenter server."""

    def get(self, request, server):
        """Clear cache and redirect to dashboard."""
        cache.delete(get_cache_key(server))
        messages.info(request, f"Cache cleared for {server}. Enter credentials to sync again.")
        return redirect(f"/plugins/vcenter/?server={server}")


class VCenterSyncView(PluginPermissionMixin, View):
    """Async sync endpoint for htmx - connects to vCenter and caches VMs."""

    def post(self, request):
        """Connect to vCenter and fetch VMs, return htmx response."""
        from django.http import HttpResponse

        form = VCenterConnectForm(request.POST)

        if not form.is_valid():
            return HttpResponse(
                '<div class="alert alert-danger"><i class="mdi mdi-alert-circle"></i> '
                "Invalid form data. Please check your inputs.</div>",
                status=400,
            )

        server = form.cleaned_data["server"]
        username, password = resolve_credentials(server, form)
        verify_ssl = form.cleaned_data.get("verify_ssl", False)

        # Connect and fetch VMs (this is the slow part with Duo MFA)
        vms, error = connect_and_fetch(server, username, password, verify_ssl)

        if error:
            return HttpResponse(
                f'<div class="alert alert-danger"><i class="mdi mdi-alert-circle"></i> '
                f"<strong>Connection Failed:</strong> {error}</div>",
                status=400,
            )

        # Cache the data (no timeout - persists until manual refresh)
        cache_data = {
            "vms": vms,
            "timestamp": timezone.now().isoformat(),
            "server": server,
            "count": len(vms),
        }
        cache.set(get_cache_key(server), cache_data, None)

        # Add success message for the redirected page
        messages.success(request, f"Successfully synced {len(vms)} VMs from {server}")

        # Return HX-Redirect header to trigger page reload with new data
        response = HttpResponse(status=200)
        response["HX-Redirect"] = f"/plugins/vcenter/?server={server}"
        return response


class VMImportView(PluginPermissionMixin, View):
    """Import selected VMs from vCenter to NetBox."""

    permission_required = "virtualization.add_virtualmachine"

    template_name = "netbox_vcenter/import.html"

    def get(self, request):
        """Show import preview/confirmation page."""
        selected_vms_json = request.GET.get("vms", "[]")
        server = request.GET.get("server", "")

        try:
            selected_vm_names = json.loads(selected_vms_json)
        except json.JSONDecodeError:
            selected_vm_names = []

        if not selected_vm_names:
            messages.warning(request, "No VMs selected for import")
            return redirect("plugins:netbox_vcenter:dashboard")

        # Get VM details from cache
        cached_data = get_cached_data(server)
        if not cached_data:
            messages.error(request, f"No cached data for {server}. Please sync first.")
            return redirect("plugins:netbox_vcenter:dashboard")

        # Filter to selected VMs
        all_vms = cached_data.get("vms", [])
        vms_to_import = [vm for vm in all_vms if vm.get("name") in selected_vm_names]

        # Get name matching config and check which VMs already exist in NetBox
        match_mode, match_pattern = get_name_match_config()
        existing_normalized = {
            normalize_name(name, match_mode, match_pattern)
            for name in VirtualMachine.objects.values_list("name", flat=True)
        }
        for vm in vms_to_import:
            vm_normalized = normalize_name(vm.get("name", ""), match_mode, match_pattern)
            vm["exists_in_netbox"] = vm_normalized in existing_normalized

        initial = {
            "selected_vms": json.dumps(selected_vm_names),
            "vcenter_server": server,
        }

        # Pre-select the discovered vCenter cluster if every selected VM
        # reports the same one and it maps to exactly one NetBox Cluster,
        # while leaving the dropdown editable.
        discovered_clusters = {vm.get("cluster") for vm in vms_to_import}
        if len(discovered_clusters) == 1:
            (discovered_cluster_name,) = discovered_clusters
            if discovered_cluster_name:
                matches = Cluster.objects.filter(name__iexact=discovered_cluster_name)
                if matches.count() == 1:
                    initial["cluster"] = matches.first().pk

        form = VMImportForm(initial=initial)

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "vms": vms_to_import,
                "server": server,
                "new_count": len([v for v in vms_to_import if not v.get("exists_in_netbox")]),
                "existing_count": len([v for v in vms_to_import if v.get("exists_in_netbox")]),
                "sync_cluster": get_import_config()["sync_cluster"],
            },
        )

    def post(self, request):
        """Import the selected VMs to NetBox."""
        form = VMImportForm(request.POST)

        if not form.is_valid():
            messages.error(request, "Invalid form data")
            return redirect("plugins:netbox_vcenter:dashboard")

        selected_vm_names = form.cleaned_data["selected_vms"]
        server = form.cleaned_data["vcenter_server"]
        cluster = form.cleaned_data["cluster"]
        update_existing = form.cleaned_data.get("update_existing", False)

        # Get VM details from cache
        cached_data = get_cached_data(server)
        if not cached_data:
            messages.error(request, f"No cached data for {server}. Please sync first.")
            return redirect("plugins:netbox_vcenter:dashboard")

        # Filter to selected VMs
        all_vms = cached_data.get("vms", [])
        vms_to_import = [vm for vm in all_vms if vm.get("name") in selected_vm_names]

        # Get name matching config for duplicate detection
        match_mode, match_pattern = get_name_match_config()

        # Get import configuration
        import_config = get_import_config()
        normalize_names = import_config["normalize_name"]
        default_tag_slug = import_config["default_tag"]
        default_role_slug = import_config["default_role"]
        default_platform_slug = import_config["default_platform"]
        platform_mappings = import_config["platform_mappings"]

        # Look up default tag, role, platform, VRF, tenant if configured
        default_tag = None
        default_role = None
        default_platform = None

        if default_tag_slug:
            try:
                default_tag = Tag.objects.get(slug=default_tag_slug)
            except Tag.DoesNotExist:
                logger.warning(f"Default tag '{default_tag_slug}' not found in NetBox")

        if default_role_slug:
            try:
                from dcim.models import DeviceRole

                default_role = DeviceRole.objects.get(slug=default_role_slug)
            except Exception:
                logger.warning(f"Default role '{default_role_slug}' not found in NetBox")

        if default_platform_slug:
            try:
                default_platform = Platform.objects.get(slug=default_platform_slug)
            except Platform.DoesNotExist:
                logger.warning(f"Default platform '{default_platform_slug}' not found in NetBox")

        default_vrf, default_tenant = get_default_vrf_and_tenant(import_config)
        guest_os_cf = get_guest_os_custom_field(import_config)
        sync_cluster = import_config["sync_cluster"]
        cluster_resolver = ClusterResolver(import_config)

        # Build map of normalized names to existing NetBox VMs
        existing_vm_map = {}
        for vm in VirtualMachine.objects.all():
            normalized = normalize_name(vm.name, match_mode, match_pattern)
            existing_vm_map[normalized] = vm

        # Import/Update VMs
        created = 0
        updated = 0
        skipped = 0
        duplicates = []
        errors = []

        # Normalized name -> vCenter name of VMs already handled in this batch, so
        # two vCenter VMs that normalize to the same NetBox name (e.g. "server01b"
        # and "SERVER01b.example.com") don't collide on create (#17).
        seen_in_batch = {}

        for vm_data in vms_to_import:
            vm_name = vm_data.get("name")
            vm_normalized = normalize_name(vm_name, match_mode, match_pattern)

            if vm_normalized in seen_in_batch:
                skipped += 1
                duplicates.append(f"{vm_name}: duplicate of {seen_in_batch[vm_normalized]} in this batch")
                continue
            seen_in_batch[vm_normalized] = vm_name

            # Determine name to use for import
            import_name = get_name_for_import(vm_name, normalize_names, match_mode, match_pattern)

            # Check if VM already exists
            existing_vm = existing_vm_map.get(vm_normalized)

            if existing_vm:
                if update_existing:
                    try:
                        # Update existing VM specs
                        existing_vm.vcpus = vm_data.get("vcpus")
                        existing_vm.memory = vm_data.get("memory_mb")
                        existing_vm.status = "active" if vm_data.get("power_state") == "on" else "offline"

                        # Move to the cluster vCenter reports (its vSphere cluster or standalone host)
                        if sync_cluster:
                            target_cluster = cluster_resolver.resolve(vm_data)
                            if target_cluster and existing_vm.cluster_id != target_cluster.pk:
                                cluster_resolver.move_vm(existing_vm, vm_data, target_cluster)

                        # Update role and platform if configured and not already set
                        if default_role and not existing_vm.role:
                            existing_vm.role = default_role
                        if not existing_vm.platform:
                            if default_platform:
                                existing_vm.platform = default_platform
                            elif platform_mappings:
                                # Try to map guest OS to platform
                                guest_os = vm_data.get("guest_os")
                                mapped_platform = get_platform_for_guest_os(guest_os, platform_mappings)
                                if mapped_platform:
                                    existing_vm.platform = mapped_platform

                        # Sync interfaces (IP, MAC, connected status) if available
                        if vm_data.get("interfaces") or vm_data.get("primary_ip"):
                            self._sync_vm_interfaces(existing_vm, vm_data, vrf=default_vrf, tenant=default_tenant)

                        # Sync disks before setting the aggregate disk size: NetBox
                        # validates VirtualMachine.disk against the sum of its
                        # currently saved VirtualDisk records, so the child disks
                        # must be brought up to date first or full_clean() below
                        # will reject the new aggregate as a mismatch.
                        disks = vm_data.get("disks")
                        if disks:
                            sync_vm_disks(existing_vm, disks)

                        existing_vm.disk = vm_data.get("disk_mb")

                        # vCenter Notes -> NetBox comments (only when vCenter has notes that differ)
                        if import_config["sync_vm_notes"] and notes_differ(vm_data, existing_vm):
                            existing_vm.comments = vm_data["notes"].strip()

                        apply_guest_os(existing_vm, vm_data.get("guest_os"), guest_os_cf)

                        existing_vm.full_clean()
                        existing_vm.save()

                        # Add tag if configured
                        if default_tag:
                            existing_vm.tags.add(default_tag)

                        updated += 1
                    except Exception as e:
                        errors.append(f"{vm_name}: {str(e)}")
                        logger.error(f"Error updating VM {vm_name}: {e}")
                else:
                    skipped += 1
                continue

            try:
                # Determine status based on power state
                status = "active" if vm_data.get("power_state") == "on" else "offline"

                # Determine platform - use default if set, otherwise try guest OS mapping
                vm_platform = default_platform
                if not vm_platform and platform_mappings:
                    guest_os = vm_data.get("guest_os")
                    vm_platform = get_platform_for_guest_os(guest_os, platform_mappings)

                # With sync_cluster, place new VMs in the cluster vCenter reports,
                # falling back to the cluster selected in the form.
                vm_cluster = (cluster_resolver.resolve(vm_data) if sync_cluster else None) or cluster

                # Create the VM with normalized or original name
                vm = VirtualMachine(
                    name=import_name,
                    cluster=vm_cluster,
                    vcpus=vm_data.get("vcpus"),
                    memory=vm_data.get("memory_mb"),
                    disk=vm_data.get("disk_mb"),
                    status=status,
                    role=default_role,
                    platform=vm_platform,
                    # Use the vCenter VM's Notes as comments when present (#18)
                    comments=(vm_data.get("notes") or "").strip()
                    or f"Imported from vCenter {server} on {timezone.now().strftime('%Y-%m-%d %H:%M')}",
                )
                apply_guest_os(vm, vm_data.get("guest_os"), guest_os_cf)
                vm.full_clean()
                vm.save()
                existing_vm_map[vm_normalized] = vm

                # Add tag if configured
                if default_tag:
                    vm.tags.add(default_tag)

                # Sync interfaces (IP, MAC, connected status) if available
                if vm_data.get("interfaces") or vm_data.get("primary_ip"):
                    self._sync_vm_interfaces(vm, vm_data, vrf=default_vrf, tenant=default_tenant)

                # Sync disks if available
                disks = vm_data.get("disks")
                if disks:
                    sync_vm_disks(vm, disks)

                created += 1

            except Exception as e:
                errors.append(f"{vm_name}: {str(e)}")
                logger.error(f"Error importing VM {vm_name}: {e}")

        # Build result message
        if created:
            if sync_cluster:
                messages.success(request, f"Created {created} VM(s)")
            else:
                messages.success(request, f"Created {created} VM(s) in cluster '{cluster.name}'")
        if updated:
            messages.success(request, f"Updated {updated} existing VM(s)")
        if skipped:
            already = skipped - len(duplicates)
            if already:
                messages.info(request, f"Skipped {already} VM(s) (already exist, update not selected)")
            if duplicates:
                messages.info(
                    request,
                    f"Skipped {len(duplicates)} VM(s) with duplicate names: {'; '.join(duplicates[:3])}",
                )
        if errors:
            messages.warning(request, f"Failed: {len(errors)} VM(s): {'; '.join(errors[:3])}")
        cluster_resolver.report(request)

        return redirect("plugins:netbox_vcenter:dashboard")

    def _find_or_create_ip(self, host, interface, is_ipv6, vrf=None, tenant=None):
        """
        Find an existing IPAM record for a host address, or create one.

        Reuses an existing record for the host regardless of its prefix
        length, instead of creating a duplicate under a hardcoded /32 (or
        /128). When a new record is created, its prefix length is derived
        from the most specific containing NetBox Prefix.
        """
        existing_qs = IPAddress.objects.filter(address__net_host=host)
        if vrf:
            existing_qs = existing_qs.filter(vrf=vrf)
        ip_obj = existing_qs.first()

        if ip_obj is None:
            prefix_qs = Prefix.objects.filter(prefix__net_contains_or_equals=host)
            if vrf:
                prefix_qs = prefix_qs.filter(vrf=vrf)
            containing_prefix = max(prefix_qs, key=lambda p: p.prefix.prefixlen, default=None)
            mask_length = containing_prefix.prefix.prefixlen if containing_prefix else (128 if is_ipv6 else 32)

            # Pass an IPNetwork, not a str: the in-memory object is later used as
            # the VM's primary IP, and VirtualMachine.clean() reads address.version.
            ip_obj = IPAddress(
                address=IPNetwork(f"{host}/{mask_length}"),
                assigned_object=interface,
                vrf=vrf,
                tenant=tenant,
            )
            ip_obj.save()
        elif ip_obj.assigned_object != interface:
            ip_obj.assigned_object = interface
            ip_obj.save()

        return ip_obj

    def _sync_vm_interfaces(self, vm, vm_data, vrf=None, tenant=None):
        """
        Sync all of a VM's network interfaces, attaching their IP addresses
        and setting the VM's primary IP.

        Interfaces are named to match vSphere's own adapter numbering (e.g.
        "Network Adapter 1" -> "eth1"). Each reported IP is reused from
        IPAM if it already exists (see _find_or_create_ip) and assigned to
        the specific interface that reported it, rather than a single
        catch-all interface.
        """
        interfaces_data = vm_data.get("interfaces") or []
        primary_ip = vm_data.get("primary_ip")
        primary_ip_obj = None
        default_interface = None
        vminterface_ct = ContentType.objects.get_for_model(VMInterface)

        for iface_data in interfaces_data:
            name = iface_data.get("name")
            if not name:
                continue

            connected = bool(iface_data.get("connected", True))
            vm_interface, created = VMInterface.objects.get_or_create(
                virtual_machine=vm,
                name=name,
                defaults={"enabled": connected},
            )
            if not created and vm_interface.enabled != connected:
                vm_interface.enabled = connected
                vm_interface.save()

            if default_interface is None:
                default_interface = vm_interface

            mac = iface_data.get("mac")
            if mac:
                mac_obj, _ = MACAddress.objects.get_or_create(
                    mac_address=mac,
                    assigned_object_type=vminterface_ct,
                    assigned_object_id=vm_interface.pk,
                )
                if vm_interface.primary_mac_address_id != mac_obj.pk:
                    vm_interface.primary_mac_address = mac_obj
                    vm_interface.save()

            for ip in iface_data.get("ip_addresses", []):
                if not ip or ip.startswith("fe80:"):
                    continue
                is_ipv6 = ":" in ip
                ip_obj = self._find_or_create_ip(ip, vm_interface, is_ipv6, vrf=vrf, tenant=tenant)
                if primary_ip and ip == primary_ip:
                    primary_ip_obj = ip_obj

        # Fall back to a default interface if the primary IP wasn't reported
        # under any specific NIC (e.g. mismatched guest.net data).
        if primary_ip and primary_ip_obj is None and not primary_ip.startswith("fe80:"):
            if default_interface is None:
                default_interface, _ = VMInterface.objects.get_or_create(
                    virtual_machine=vm, name="eth1", defaults={"enabled": True}
                )
            is_ipv6 = ":" in primary_ip
            primary_ip_obj = self._find_or_create_ip(primary_ip, default_interface, is_ipv6, vrf=vrf, tenant=tenant)

        if primary_ip_obj:
            is_ipv6 = ":" in primary_ip
            if is_ipv6:
                if vm.primary_ip6 != primary_ip_obj:
                    vm.primary_ip6 = primary_ip_obj
                    vm.save()
            else:
                if vm.primary_ip4 != primary_ip_obj:
                    vm.primary_ip4 = primary_ip_obj
                    vm.save()


class VMComparisonView(PluginPermissionMixin, View):
    """Compare vCenter VMs with NetBox VMs."""

    template_name = "netbox_vcenter/compare.html"

    def get(self, request):
        """Show comparison between vCenter and NetBox VMs."""
        server = request.GET.get("server", "")

        # Get name matching config
        match_mode, match_pattern = get_name_match_config()
        compare_config = get_import_config()
        sync_notes = compare_config["sync_vm_notes"]
        sync_cluster = compare_config["sync_cluster"]

        # Get vCenter VMs from cache
        cached_data = get_cached_data(server) if server else None
        vcenter_vms = cached_data.get("vms", []) if cached_data else []

        # Build maps: normalized_name -> original data
        vcenter_normalized_map = {}  # normalized -> vm_data
        for vm in vcenter_vms:
            name = vm.get("name", "")
            normalized = normalize_name(name, match_mode, match_pattern)
            vcenter_normalized_map[normalized] = vm

        # Get NetBox VMs
        netbox_vms = VirtualMachine.objects.select_related("cluster", "primary_ip4", "primary_ip6")
        netbox_normalized_map = {}  # normalized -> vm_object
        for vm in netbox_vms:
            normalized = normalize_name(vm.name, match_mode, match_pattern)
            netbox_normalized_map[normalized] = vm

        vcenter_normalized = set(vcenter_normalized_map.keys())
        netbox_normalized = set(netbox_normalized_map.keys())

        # Categorize VMs by normalized names
        in_both = vcenter_normalized & netbox_normalized
        only_in_vcenter = vcenter_normalized - netbox_normalized
        only_in_netbox = netbox_normalized - vcenter_normalized

        # Build comparison lists
        comparison = {
            "in_both": [],
            "only_in_vcenter": [],
            "only_in_netbox": [],
        }

        # VMs in both - check for spec differences
        for normalized in sorted(in_both):
            vc_vm = vcenter_normalized_map.get(normalized, {})
            nb_vm = netbox_normalized_map.get(normalized)

            diff = {
                "name": vc_vm.get("name", normalized),  # Show original vCenter name
                "netbox_name": nb_vm.name if nb_vm else None,  # Show NetBox name if different
                "vcenter": vc_vm,
                "netbox": {
                    "vcpus": nb_vm.vcpus if nb_vm else None,
                    "memory_mb": nb_vm.memory if nb_vm else None,
                    "disk_mb": nb_vm.disk if nb_vm else None,
                    "status": nb_vm.status if nb_vm else None,
                    "primary_ip": ", ".join(sorted(netbox_primary_ip_hosts(nb_vm))) if nb_vm else None,
                    "comments": nb_vm.comments if nb_vm else None,
                    "cluster": nb_vm.cluster.name if nb_vm and nb_vm.cluster_id else None,
                },
                "vcenter_cluster": vcenter_cluster_name(vc_vm),
                "diffs": get_vm_differences(vc_vm, nb_vm, sync_notes, sync_cluster) if nb_vm else {},
            }
            diff["has_differences"] = any(diff["diffs"].values())

            comparison["in_both"].append(diff)

        # VMs only in vCenter
        for normalized in sorted(only_in_vcenter):
            vc_vm = vcenter_normalized_map.get(normalized, {})
            comparison["only_in_vcenter"].append(vc_vm if vc_vm else {"name": normalized})

        # VMs only in NetBox
        for normalized in sorted(only_in_netbox):
            nb_vm = netbox_normalized_map.get(normalized)
            comparison["only_in_netbox"].append(
                {
                    "name": nb_vm.name if nb_vm else normalized,
                    "vcpus": nb_vm.vcpus if nb_vm else None,
                    "memory_mb": nb_vm.memory if nb_vm else None,
                    "cluster": nb_vm.cluster.name if nb_vm and nb_vm.cluster else None,
                }
            )

        # Get all servers for selector
        config = settings.PLUGINS_CONFIG.get("netbox_vcenter", {})
        servers = config.get("vcenter_servers", [])

        return render(
            request,
            self.template_name,
            {
                "server": server,
                "servers": servers,
                "cached_data": cached_data,
                "comparison": comparison,
                "in_both_count": len(comparison["in_both"]),
                "only_vcenter_count": len(comparison["only_in_vcenter"]),
                "only_netbox_count": len(comparison["only_in_netbox"]),
                "diff_count": len([c for c in comparison["in_both"] if c.get("has_differences")]),
            },
        )


class SyncDifferencesView(PluginPermissionMixin, View):
    """Sync all VMs with spec differences from vCenter to NetBox."""

    permission_required = "virtualization.change_virtualmachine"

    def post(self, request):
        """Sync VMs that have differences between vCenter and NetBox."""
        server = request.POST.get("server", "")

        if not server:
            messages.error(request, "No server specified")
            return redirect("plugins:netbox_vcenter:compare")

        # Get cached vCenter data
        cached_data = get_cached_data(server)
        if not cached_data:
            messages.error(request, f"No cached data for {server}. Please sync first.")
            return redirect(f"/plugins/vcenter/compare/?server={server}")

        vcenter_vms = cached_data.get("vms", [])

        # Get name matching config
        match_mode, match_pattern = get_name_match_config()

        # Get import config for tag/role/platform
        import_config = get_import_config()
        default_tag_slug = import_config["default_tag"]
        default_vrf, default_tenant = get_default_vrf_and_tenant(import_config)
        guest_os_cf = get_guest_os_custom_field(import_config)
        sync_cluster = import_config["sync_cluster"]
        cluster_resolver = ClusterResolver(import_config)

        default_tag = None
        if default_tag_slug:
            try:
                default_tag = Tag.objects.get(slug=default_tag_slug)
            except Tag.DoesNotExist:
                pass

        # Build maps
        vcenter_normalized_map = {}
        for vm in vcenter_vms:
            name = vm.get("name", "")
            normalized = normalize_name(name, match_mode, match_pattern)
            vcenter_normalized_map[normalized] = vm

        netbox_normalized_map = {}
        for vm in VirtualMachine.objects.select_related("cluster", "primary_ip4", "primary_ip6"):
            normalized = normalize_name(vm.name, match_mode, match_pattern)
            netbox_normalized_map[normalized] = vm

        # Find VMs in both
        in_both = set(vcenter_normalized_map.keys()) & set(netbox_normalized_map.keys())

        updated = 0
        errors = []

        for normalized in in_both:
            vc_vm = vcenter_normalized_map.get(normalized)
            nb_vm = netbox_normalized_map.get(normalized)

            if not vc_vm or not nb_vm:
                continue

            diffs = get_vm_differences(vc_vm, nb_vm, import_config["sync_vm_notes"], sync_cluster)
            if not any(diffs.values()):
                continue

            try:
                # Update NetBox VM with vCenter specs
                nb_vm.vcpus = vc_vm.get("vcpus")
                nb_vm.memory = vc_vm.get("memory_mb")
                nb_vm.status = "active" if vc_vm.get("power_state") == "on" else "offline"

                if diffs["cluster"]:
                    target_cluster = cluster_resolver.resolve(vc_vm)
                    if target_cluster:
                        cluster_resolver.move_vm(nb_vm, vc_vm, target_cluster)

                # Sync disks before setting the aggregate disk size: NetBox
                # validates VirtualMachine.disk against the sum of its
                # currently saved VirtualDisk records, so the child disks
                # must be brought up to date first or full_clean() below
                # will reject the new aggregate as a mismatch.
                disks = vc_vm.get("disks")
                if disks:
                    sync_vm_disks(nb_vm, disks)

                nb_vm.disk = vc_vm.get("disk_mb")

                if diffs["notes"]:
                    nb_vm.comments = vc_vm["notes"].strip()

                apply_guest_os(nb_vm, vc_vm.get("guest_os"), guest_os_cf)

                nb_vm.full_clean()
                nb_vm.save()

                # Changed primary IP: sync interfaces/IPs and repoint primary IP (#15)
                if diffs["primary_ip"]:
                    VMImportView()._sync_vm_interfaces(nb_vm, vc_vm, vrf=default_vrf, tenant=default_tenant)

                # Add tag if configured
                if default_tag:
                    nb_vm.tags.add(default_tag)

                updated += 1
            except Exception as e:
                errors.append(f"{nb_vm.name}: {str(e)}")
                logger.error(f"Error syncing VM {nb_vm.name}: {e}")

        if updated:
            messages.success(request, f"Synced {updated} VM(s) from {server}")
        if errors:
            messages.warning(request, f"Failed: {len(errors)} VM(s): {'; '.join(errors[:3])}")
        if not updated and not errors:
            messages.info(request, "No VMs needed syncing")
        cluster_resolver.report(request)

        return redirect(f"/plugins/vcenter/compare/?server={server}")
