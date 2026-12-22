#!/usr/bin/env bash
set -euo pipefail

./docker-desktop-update.sh
sleep 10
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update
kubectl create namespace monitoring --dry-run=client -o yaml | kubectl apply -f -
helm upgrade --install prometheus prometheus-community/kube-prometheus-stack --values prometheus-stack-values.yaml --version 96.9.1 -n monitoring
helm upgrade --install adapter prometheus-community/prometheus-adapter --values prometheus-adapter-values.yaml --version 5.5.0 -n monitoring