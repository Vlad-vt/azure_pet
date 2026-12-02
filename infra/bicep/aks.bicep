// AKS target for the Helm chart (infra/helm/skumatch, values-aks.yaml).
// Designed and validated in CI (bicep build + helm lint + kubeconform); NOT deployed — the
// project's budget forbids a standing cluster (see docs/adr/002-aca-vs-aks-tco.md).
//
// Cheapest production-shaped cluster: Free control-plane tier, one system node pool
// (Standard_B2s, autoscaler 1–2), Azure CNI Overlay + Cilium, OIDC issuer + workload identity,
// managed NGINX ingress (application routing add-on), automatic patch upgrades.
targetScope = 'resourceGroup'

param location string = resourceGroup().location
param namePrefix string = 'skumatch'
param kubernetesVersion string = '1.31'

@allowed(['Free', 'Standard'])
param tier string = 'Free'

param nodeVmSize string = 'Standard_B2s'

@minValue(1)
param nodeMinCount int = 1

@maxValue(5)
param nodeMaxCount int = 2

@description('Kubernetes namespace and service account the app runs as (workload identity).')
param appNamespace string = 'skumatch'
param appServiceAccount string = 'skumatch'

param tags object = {
  project: 'skumatch'
  'managed-by': 'bicep'
  purpose: 'aks-target'
}

resource aks 'Microsoft.ContainerService/managedClusters@2024-08-01' = {
  name: '${namePrefix}-aks'
  location: location
  tags: tags
  sku: {
    name: 'Base'
    tier: tier
  }
  identity: { type: 'SystemAssigned' }
  properties: {
    kubernetesVersion: kubernetesVersion
    dnsPrefix: '${namePrefix}-aks'
    enableRBAC: true
    disableLocalAccounts: true
    aadProfile: {
      managed: true
      enableAzureRBAC: true
    }
    agentPoolProfiles: [
      {
        name: 'system'
        mode: 'System'
        vmSize: nodeVmSize
        osType: 'Linux'
        osSKU: 'AzureLinux'
        count: nodeMinCount
        enableAutoScaling: true
        minCount: nodeMinCount
        maxCount: nodeMaxCount
        osDiskType: 'Managed'
        osDiskSizeGB: 64
        maxPods: 60
        upgradeSettings: { maxSurge: '1' }
      }
    ]
    networkProfile: {
      networkPlugin: 'azure'
      networkPluginMode: 'overlay'
      networkDataplane: 'cilium'
      networkPolicy: 'cilium'
      loadBalancerSku: 'standard'
    }
    oidcIssuerProfile: { enabled: true }
    securityProfile: {
      workloadIdentity: { enabled: true }
      imageCleaner: {
        enabled: true
        intervalHours: 168
      }
    }
    ingressProfile: {
      webAppRouting: { enabled: true }
    }
    autoUpgradeProfile: {
      upgradeChannel: 'patch'
      nodeOSUpgradeChannel: 'NodeImage'
    }
    apiServerAccessProfile: {
      disableRunCommand: true
    }
  }
}

// Identity the pods use through workload identity (e.g. for a future Entra-authenticated
// PostgreSQL login or Azure OpenAI calls) — no secrets mounted into pods.
resource appIdentity 'Microsoft.ManagedIdentity/userAssignedIdentities@2023-01-31' = {
  name: '${namePrefix}-aks-app'
  location: location
  tags: tags
}

resource federation 'Microsoft.ManagedIdentity/userAssignedIdentities/federatedIdentityCredentials@2023-01-31' = {
  parent: appIdentity
  name: 'aks-${appNamespace}-${appServiceAccount}'
  properties: {
    issuer: aks.properties.oidcIssuerProfile.issuerURL
    subject: 'system:serviceaccount:${appNamespace}:${appServiceAccount}'
    audiences: ['api://AzureADTokenExchange']
  }
}

output clusterName string = aks.name
output oidcIssuerUrl string = aks.properties.oidcIssuerProfile.issuerURL
output appIdentityClientId string = appIdentity.properties.clientId
