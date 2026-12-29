param location string = resourceGroup().location
param resourceTags object = {}

@description('RFC 1918 IPv4 /16 for the dedicated deployment network.')
param vnetPrefix string

@description('One public IPv4 observed by the orchestrator. No prefix or list.')
param operatorIp string

func isPrivate(network string, bits int) bool => contains([
  bits >= 8 && startsWith(network, '10.')
  bits >= 12 && parseCidr('${network}/12').network == '172.16.0.0'
  bits >= 16 && startsWith(network, '192.168.')
], true)

var address = parseCidr(vnetPrefix)
var caller = parseCidr('${operatorIp}/32')
var prefix = vnetPrefix == '${address.network}/16' && isPrivate(address.network, 16)
  ? vnetPrefix
  : fail('vnetPrefix must be an aligned RFC 1918 IPv4 /16.')
// The orchestrator checks global routability. Never accept a caller-supplied prefix here.
var firstOctet = int(split(operatorIp, '.')[0])
var unicast = firstOctet > 0 && firstOctet < 224 && firstOctet != 127 && !startsWith(operatorIp, '169.254.')
var sshSource = unicast && caller.network == operatorIp && caller.cidr == 32 && !isPrivate(operatorIp, 32)
  ? '${operatorIp}/32'
  : fail('operatorIp must be one public IPv4 address.')

// Outbound NAT is independent of the jump VM's inbound address.
resource outboundIp 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: 'pip-hls-egress'
  location: location
  tags: resourceTags
  sku: { name: 'Standard' }
  properties: {
    publicIPAddressVersion: 'IPv4'
    publicIPAllocationMethod: 'Static'
  }
}

resource nat 'Microsoft.Network/natGateways@2024-05-01' = {
  name: 'nat-hls-egress'
  location: location
  tags: resourceTags
  sku: { name: 'Standard' }
  properties: {
    publicIpAddresses: [{ id: outboundIp.id }]
  }
}

// The default NSG rules deny unsolicited Internet traffic.
resource workloads 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-hls-workloads'
  location: location
  tags: resourceTags
}

resource jumpGroup 'Microsoft.Network/networkSecurityGroups@2024-05-01' = {
  name: 'nsg-hls-jump'
  location: location
  tags: resourceTags
  properties: {
    securityRules: [
      {
        name: 'AllowOperatorSSH'
        properties: {
          priority: 100
          direction: 'Inbound'
          access: 'Allow'
          protocol: 'Tcp'
          sourceAddressPrefix: sshSource
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '22'
        }
      }
      {
        // Override the default AllowVnetInBound and AllowAzureLoadBalancerInBound.
        name: 'DenyOtherInbound'
        properties: {
          priority: 110
          direction: 'Inbound'
          access: 'Deny'
          protocol: '*'
          sourceAddressPrefix: '*'
          sourcePortRange: '*'
          destinationAddressPrefix: '*'
          destinationPortRange: '*'
        }
      }
    ]
  }
}

var outbound = {
  defaultOutboundAccess: false
  natGateway: { id: nat.id }
}
var workload = {
  ...outbound
  networkSecurityGroup: { id: workloads.id }
}
var aci = {
  ...workload
  delegations: [{ name: 'aci', properties: { serviceName: 'Microsoft.ContainerInstance/containerGroups' } }]
}

resource vnet 'Microsoft.Network/virtualNetworks@2024-05-01' = {
  name: 'vnet-hls-private'
  location: location
  tags: resourceTags
  properties: {
    addressSpace: { addressPrefixes: [prefix] }
    subnets: [
      {
        name: 'snet-pe'
        properties: {
          addressPrefix: cidrSubnet(prefix, 24, 0)
          defaultOutboundAccess: false
          privateEndpointNetworkPolicies: 'Disabled'
        }
      }
      {
        name: 'snet-aci'
        properties: { ...aci, addressPrefix: cidrSubnet(prefix, 24, 1) }
      }
      {
        name: 'snet-runner'
        properties: { ...aci, addressPrefix: cidrSubnet(prefix, 24, 2) }
      }
      {
        name: 'snet-aca-infra'
        properties: {
          ...workload
          addressPrefix: cidrSubnet(prefix, 23, 2)
          delegations: [{ name: 'aca', properties: { serviceName: 'Microsoft.App/environments' } }]
        }
      }
      {
        name: 'snet-gateway'
        properties: {
          ...workload
          addressPrefix: cidrSubnet(prefix, 27, 24)
          delegations: [{ name: 'gateway', properties: { serviceName: 'Microsoft.PowerPlatform/vnetaccesslinks' } }]
          serviceEndpoints: [{ service: 'Microsoft.AzureActiveDirectory' }, { service: 'Microsoft.Storage' }]
        }
      }
      {
        name: 'snet-acr'
        properties: {
          ...workload
          addressPrefix: cidrSubnet(prefix, 27, 25)
          serviceEndpoints: [
            { service: 'Microsoft.AzureActiveDirectory' }
            { service: 'Microsoft.EventHub' }
            { service: 'Microsoft.KeyVault' }
            { service: 'Microsoft.Storage' }
          ]
        }
      }
      {
        name: 'snet-jump'
        properties: {
          ...outbound
          addressPrefix: cidrSubnet(prefix, 28, 52)
          networkSecurityGroup: { id: jumpGroup.id }
        }
      }
    ]
  }
}

output vnetId string = vnet.id
