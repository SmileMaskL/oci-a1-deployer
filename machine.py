"""Provision one small Arm or AMD VM in the existing Osaka home network."""
import ipaddress
import os
import re

import oci

from ledger import check, digest

REGION = 'ap-osaka-1'
SHAPE = 'VM.Standard.A1.Flex'


MICRO = 'VM.Standard.E2.1.Micro'


def target(key):
    check(isinstance(key, str) and re.fullmatch(r'v5-[1-9][0-9]{0,11}', key))
    return MICRO if int(key[3:]) % 2 else SHAPE


def matches(vm, shape, *, request=False):
    if shape not in (SHAPE, MICRO) or vm.shape != shape:
        return False
    size = vm.shape_config
    if shape == MICRO and request:
        return size is None  # fixed shape, never request a flexible SKU
    if shape == MICRO and size is None:
        return True  # fixed shape may omit configuration on readback
    return bool(size and size.ocpus == 1 and size.memory_in_gbs == (6 if shape == SHAPE else 1))


def pages(fn, *args, **kw):
    results, seen = [], set()
    for _ in range(100):
        res = fn(*args, **kw)
        check(res.status == 200 and type(res.data) is list)
        results.extend(res.data)
        token = res.next_page
        if token is None:
            check(res.has_next_page is False)
            return results
        check(res.has_next_page is True and isinstance(token, str) and token.strip() and token not in seen)
        seen.add(token)
        kw['page'] = token
    check(False)


class Host:
    def __init__(self, cfg, identity, key):
        check(set(identity) == {'user', 'tenancy', 'region', 'fingerprint'})
        check(identity['region'] == REGION and digest(identity['user']) == cfg['dedicated'])
        check(identity['user'].startswith('ocid1.user.oc1..') and identity['tenancy'].startswith('ocid1.tenancy.oc1..'))
        check(cfg['exclusive_free'] is True and cfg['min_scopes'] >= 1)
        self.c = cfg
        self.root = identity['tenancy']
        self.no_retry = oci.retry.NoneRetryStrategy()
        os.environ['OCI_HEADER_PARSING_ERROR_MAX_RETRIES'] = '0'

        def client(cls):
            return cls(dict(identity, key_content=key), retry_strategy=self.no_retry, timeout=(5, 13))

        self.vm = client(oci.core.ComputeClient)
        self.storage = client(oci.core.BlockstorageClient)
        self.net = client(oci.core.VirtualNetworkClient)
        self.identity = client(oci.identity.IdentityClient)
        self.billing = client(oci.osp_gateway.SubscriptionServiceClient)
        me = self.identity.get_user(identity['user']).data
        check(me.id == identity['user'] and me.compartment_id == self.root and me.lifecycle_state == 'ACTIVE')
        regions = self.identity.list_region_subscriptions(self.root)
        check(not regions.has_next_page and [x.region_name for x in regions.data if x.is_home_region] == [REGION])
        ads = self.identity.list_availability_domains(self.root)
        check(not ads.has_next_page and len(ads.data) == 1)
        self.ad = ads.data[0].name

    def budget(self):
        try:
            resp = self.billing.list_subscriptions(REGION, self.root)
        except oci.exceptions.ServiceError as exc:
            # This fallback requires an explicit, time-limited account-owner declaration.
            if (exc.status, exc.code) != (404, 'NotAuthorizedOrNotFound'):
                raise
            check(self.c['exclusive_free'] is True and self.c['allow_unavailable_plan'] is True)
            return
        check(not resp.has_next_page and len(resp.data.items) == 1)
        plan = resp.data.items[0]
        check(plan.plan_type == 'FREE_TIER' and plan.upgrade_state in (None, 'PROMO'))

    def inventory(self):
        self.budget()
        scopes = pages(self.identity.list_compartments, self.root, access_level='ANY',
                       compartment_id_in_subtree=True)
        check(all(x.lifecycle_state in ('ACTIVE', 'DELETED') for x in scopes))
        active = [self.root] + [x.id for x in scopes if x.lifecycle_state == 'ACTIVE']
        check(len(set(active)) == len(active) >= self.c['min_scopes'])
        for scope in active:
            check(all(x.lifecycle_state == 'TERMINATED' for x in pages(self.vm.list_instances, scope)))
            check(all(x.lifecycle_state == 'TERMINATED' for x in pages(self.storage.list_volumes,
                                                                        compartment_id=scope)))
            check(all(x.lifecycle_state == 'TERMINATED' for x in pages(self.storage.list_boot_volumes,
                        availability_domain=self.ad, compartment_id=scope)))
        subnets = [x for x in pages(self.net.list_subnets, self.root) if x.display_name == self.c['subnet']]
        check(len(subnets) == 1)
        listed = subnets[0]
        sub = self.net.get_subnet(listed.id).data
        check(all(getattr(listed, k) == getattr(sub, k) for k in ('id', 'vcn_id', 'compartment_id',
                  'display_name', 'cidr_block', 'security_list_ids', 'prohibit_public_ip_on_vnic', 'lifecycle_state')))
        check(sub.compartment_id == self.root and sub.lifecycle_state == 'AVAILABLE'
              and sub.prohibit_public_ip_on_vnic is False and sub.cidr_block == self.c['cidr']
              and len(sub.security_list_ids) == 1)
        check(ipaddress.ip_address(self.c['ip']) in ipaddress.ip_network(sub.cidr_block))
        acl = self.net.get_security_list(sub.security_list_ids[0]).data
        check(acl.id == sub.security_list_ids[0] and acl.vcn_id == sub.vcn_id and len(acl.ingress_security_rules) == 1)
        rule = acl.ingress_security_rules[0]
        check(rule.protocol == '6' and rule.source_type == 'CIDR_BLOCK' and rule.source.endswith('/32')
              and digest(rule.source) == self.c['ssh_source'] and rule.tcp_options.destination_port_range.min
              == rule.tcp_options.destination_port_range.max == 22)
        return sub.id

    def plan(self, sid, shape=SHAPE):
        check(shape in (SHAPE, MICRO))
        keys = self.c
        check(digest(keys['ssh']) == keys['ssh_digest'] and digest(keys['init']) == keys['init_digest'])
        imgs = pages(self.vm.list_images, self.root, operating_system='Canonical Ubuntu',
                     operating_system_version='24.04', shape=shape, sort_by='TIMECREATED', sort_order='DESC')
        suitable = [i for i in imgs if i.compartment_id is None and i.lifecycle_state == 'AVAILABLE'
                    and i.display_name.startswith('Canonical-Ubuntu-24.04-') and (('aarch64' in i.display_name.lower()) == (shape == SHAPE))]
        check(suitable and suitable[0].id)
        m = oci.core.models
        return m.LaunchInstanceDetails(availability_domain=self.ad, compartment_id=self.root,
            display_name=keys['name'], shape=shape,
            **({'shape_config': m.LaunchInstanceShapeConfigDetails(ocpus=1, memory_in_gbs=6)} if shape == SHAPE else {}),
            source_details=m.InstanceSourceViaImageDetails(image_id=suitable[0].id,
                        boot_volume_size_in_gbs=50, boot_volume_vpus_per_gb=10),
            create_vnic_details=m.CreateVnicDetails(subnet_id=sid, private_ip=keys['ip'],
                        assign_public_ip=True, assign_ipv6_ip=False),
            instance_options=m.InstanceOptions(are_legacy_imds_endpoints_disabled=True),
            metadata={'ssh_authorized_keys': keys['ssh'], 'user_data': keys['init']})

    def validate(self, vm, sid, shape=SHAPE):
        disk, nic = vm.source_details, vm.create_vnic_details
        check(matches(vm, shape, request=True) and vm.display_name == self.c['name'] and vm.compartment_id == self.root
              and vm.availability_domain == self.ad and disk.source_type == 'image'
              and disk.boot_volume_size_in_gbs == 50 and disk.boot_volume_vpus_per_gb == 10
              and nic.subnet_id == sid and nic.private_ip == self.c['ip'] and nic.assign_public_ip is True
              and nic.assign_ipv6_ip is False and vm.instance_options.are_legacy_imds_endpoints_disabled is True)

    def submit(self, vm, key):
        check(matches(vm, target(key), request=True))
        token = digest(self.c['journal'] + '-a1-' + key)
        instance = self.vm.launch_instance(vm, opc_retry_token=token, retry_strategy=self.no_retry).data
        check(instance.id and instance.shape == target(key) and instance.compartment_id == self.root)
        return digest(instance.id)

    def online(self, expected, number):
        shape = target(f"v5-{number}")
        hosts = [v for v in pages(self.vm.list_instances, self.root) if v.lifecycle_state != 'TERMINATED']
        if not hosts:
            return False
        check(len(hosts) == 1)
        vm = hosts[0]
        check(digest(vm.id) == expected and matches(vm, shape) and vm.compartment_id == self.root
              and vm.display_name == self.c['name'] and vm.availability_domain == self.ad)
        check(vm.lifecycle_state in ('PROVISIONING', 'STARTING', 'RUNNING'))
        return vm.lifecycle_state == 'RUNNING'
