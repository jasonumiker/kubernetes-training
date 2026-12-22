#!/usr/bin/env bash
set -euo pipefail

# NOTE: You need to install Prometheus (in the monitoring folder) first for this to work
helm repo add istio https://blob.istio.io/istio-release/charts
helm repo update
kubectl create namespace istio-system --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install istio-base istio/base -n istio-system --set defaultRevision=default --version=1.32.2
helm upgrade --install istiod istio/istiod -n istio-system --wait --set global.hub=mirror.gcr.io/istio --version=1.32.2
# We're using the Gateway API so don't need the Istio Ingress Gateway
#kubectl create namespace istio-ingress
#helm install istio-ingress istio/gateway -n istio-ingress --wait --version=1.32.2
helm repo add kiali https://kiali.org/helm-charts
helm upgrade --install kiali-server -n istio-system kiali/kiali-server -f kiali-values.yaml --version=2.36.1
kubectl apply -f prom-metrics.yaml
kubectl get crd gateways.gateway.networking.k8s.io &> /dev/null || \
  { kubectl kustomize "github.com/kubernetes-sigs/gateway-api/config/crd?ref=v1.7.1" | kubectl apply -f -; }