"""Traefik routing for compose_artificer consumer roles.

A role declares ROLE_traefik_* vars; these filters turn them into either Docker
provider labels or a file provider route, plus the traefik network attachment.
"""

# Entrypoint name -> router name suffix, matching the label layout roles used before
ROUTER_SUFFIXES = {"web": "-http", "web-secure": ""}


def _host_rule(hosts):
    return " || ".join(f"Host(`{host}`)" for host in hosts)


def _router_name(svc, entrypoint):
    return svc["router"] + ROUTER_SUFFIXES.get(entrypoint, f"-{entrypoint}")


def traefik_services(declared, base, compose_services, project):
    """Resolve per-service routing settings.

    declared: ROLE_traefik_services, {compose service: overrides}, default {"app": {}}
    base: role-level settings (domain, subdomain, hosts, port, scheme, network,
          middlewares, entrypoints, certresolver, healthcheck_path)
    Role-level hosts and healthcheck_path only apply to the "app" service.
    """
    router_base = project.replace("_", "-")
    services = {}
    for name, overrides in declared.items():
        if name not in compose_services:
            continue
        is_app = name == "app"
        router = router_base if is_app else f"{router_base}-{name.replace('_', '-')}"
        svc = dict(base)
        svc.update(
            router=router,
            subdomain=base["subdomain"] if is_app else router,
            hosts=list(base["hosts"]) if is_app else [],
            healthcheck_path=base["healthcheck_path"] if is_app else "",
        )
        svc.update(overrides or {})
        if not svc["hosts"]:
            svc["hosts"] = [f"{svc['subdomain']}.{svc['domain']}"]
        svc["container"] = compose_services[name].get("container_name") or f"{project}-{name}-1"
        services[name] = svc
    return services


def traefik_labels(svc):
    """Docker provider labels for one service."""
    labels = {"traefik.enable": True, "traefik.docker.network": svc["network"]}
    rule = _host_rule(svc["hosts"])

    for entrypoint in svc["entrypoints"]:
        prefix = f"traefik.http.routers.{_router_name(svc, entrypoint)}"
        labels[f"{prefix}.service"] = svc["router"]
        labels[f"{prefix}.entrypoints"] = entrypoint
        labels[f"{prefix}.rule"] = rule
        if entrypoint == "web":
            continue  # plain HTTP router only redirects, no TLS or middlewares
        labels[f"{prefix}.tls"] = True
        labels[f"{prefix}.tls.certresolver"] = svc["certresolver"]
        if svc["middlewares"]:
            labels[f"{prefix}.middlewares"] = ",".join(svc["middlewares"])
        if len(svc["hosts"]) > 1:
            labels[f"{prefix}.tls.domains[0].main"] = svc["hosts"][0]
            labels[f"{prefix}.tls.domains[0].sans"] = ",".join(svc["hosts"][1:])

    lb = f"traefik.http.services.{svc['router']}.loadbalancer"
    labels[f"{lb}.server.port"] = str(svc["port"])
    if svc["scheme"] != "http":
        labels[f"{lb}.server.scheme"] = svc["scheme"]
    if svc["healthcheck_path"]:
        labels[f"{lb}.healthcheck.path"] = svc["healthcheck_path"]
        labels[f"{lb}.healthcheck.interval"] = "30s"
    return labels


def traefik_service_patches(services, compose_services, file_mode):
    """Per compose service: attach the traefik network, add labels on Docker provider hosts.

    A service that already has a `traefik.enable` label keeps its hand-written labels.
    """
    patches = {}
    for name, svc in services.items():
        current = compose_services[name]
        networks = current.get("networks")
        # No or empty networks means the default network in compose, which must survive the attachment
        if not networks:
            networks = {"default": None, svc["network"]: None}
        elif isinstance(networks, dict):
            networks = dict(networks)
            networks.setdefault(svc["network"], None)
        elif svc["network"] not in networks:
            networks = list(networks) + [svc["network"]]

        patch = {"networks": networks}
        if not file_mode and "traefik.enable" not in (current.get("labels") or {}):
            patch["labels"] = traefik_labels(svc)
        patches[name] = patch
    return patches


def traefik_networks(services):
    """Top-level compose patch declaring the traefik networks as external."""
    networks = {svc["network"]: {"external": True} for svc in services.values()}
    return {"networks": networks} if networks else {}


def traefik_route(services):
    """File provider route. Plain HTTP needs no router: the Traefik role redirects it globally."""
    routers, backends = {}, {}
    for svc in services.values():
        entrypoints = [ep for ep in svc["entrypoints"] if ep != "web"]
        if entrypoints:
            tls = {"certResolver": svc["certresolver"]}
            if len(svc["hosts"]) > 1:
                tls["domains"] = [{"main": svc["hosts"][0], "sans": svc["hosts"][1:]}]
            router = {
                "rule": _host_rule(svc["hosts"]),
                "entryPoints": entrypoints,
                "service": svc["router"],
                "tls": tls,
            }
            if svc["middlewares"]:
                router["middlewares"] = list(svc["middlewares"])
            routers[svc["router"]] = router

        load_balancer: dict = {"servers": [{"url": f"{svc['scheme']}://{svc['container']}:{svc['port']}"}]}
        if svc["healthcheck_path"]:
            load_balancer["healthCheck"] = {"path": svc["healthcheck_path"], "interval": "30s", "timeout": "5s"}
        backends[svc["router"]] = {"loadBalancer": load_balancer}

    return {"http": {"routers": routers, "services": backends}} if backends else {}


class FilterModule:
    def filters(self):
        return {
            "artificer_traefik_services": traefik_services,
            "artificer_traefik_service_patches": traefik_service_patches,
            "artificer_traefik_networks": traefik_networks,
            "artificer_traefik_route": traefik_route,
        }
