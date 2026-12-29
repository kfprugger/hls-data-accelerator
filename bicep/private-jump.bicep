param location string = resourceGroup().location
param resourceTags object = {}
param vnetId string
param jumpSize 'Standard_B2s' | 'Standard_B2ls_v2'

@minLength(1)
param sshPublicKey string

param admin string = 'hlsadmin'

resource jumpIp 'Microsoft.Network/publicIPAddresses@2024-05-01' = {
  name: 'pip-hls-jump'
  location: location
  tags: resourceTags
  sku: { name: 'Standard' }
  properties: {
    publicIPAddressVersion: 'IPv4'
    publicIPAllocationMethod: 'Static'
  }
}

resource nic 'Microsoft.Network/networkInterfaces@2024-05-01' = {
  name: 'nic-hls-jump'
  location: location
  tags: resourceTags
  properties: {
    ipConfigurations: [
      {
        name: 'private'
        properties: {
          privateIPAllocationMethod: 'Dynamic'
          publicIPAddress: { id: jumpIp.id }
          subnet: { id: '${vnetId}/subnets/snet-jump' }
        }
      }
    ]
  }
}

resource jump 'Microsoft.Compute/virtualMachines@2024-11-01' = {
  name: 'vm-hls-jump'
  location: location
  tags: resourceTags
  properties: {
    hardwareProfile: { vmSize: jumpSize }
    storageProfile: {
      imageReference: {
        publisher: 'Canonical'
        offer: 'ubuntu-24_04-lts'
        sku: 'minimal'
        version: 'latest'
      }
      // Keep the image's minimum disk size rather than expanding it.
      osDisk: {
        createOption: 'FromImage'
        managedDisk: { storageAccountType: 'StandardSSD_LRS' }
        deleteOption: 'Delete'
      }
    }
    osProfile: {
      computerName: 'hls-jump'
      adminUsername: admin
      linuxConfiguration: {
        disablePasswordAuthentication: true
        ssh: {
          publicKeys: [
            {
              path: '/home/${admin}/.ssh/authorized_keys'
              keyData: sshPublicKey
            }
          ]
        }
      }
    }
    networkProfile: {
      networkInterfaces: [{ id: nic.id, properties: { deleteOption: 'Delete' } }]
    }
  }
}

resource shutdown 'Microsoft.DevTestLab/schedules@2018-09-15' = {
  name: 'shutdown-computevm-${jump.name}'
  location: location
  tags: resourceTags
  properties: {
    targetResourceId: jump.id
    taskType: 'ComputeVmShutdownTask'
    status: 'Enabled'
    timeZoneId: 'UTC'
    dailyRecurrence: { time: '2300' }
    notificationSettings: { status: 'Disabled' }
  }
}

output jumpName string = jump.name
output publicIp string = jumpIp.properties.ipAddress!
output privateIp string = nic.properties.ipConfigurations[0].properties.privateIPAddress!
