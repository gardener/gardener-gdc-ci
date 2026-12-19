// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

// Package candidateimages verifies that all candidate Gardener GDC components
// running on the Runtime and Seed clusters match the expected candidate image tags.
package candidateimages

import (
	"context"
	"flag"
	"fmt"
	"sort"
	"strings"
	"testing"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/util/wait"
	"sigs.k8s.io/controller-runtime/pkg/client"

	"github.com/gardener/gardener-gdc-ci/integration/pkg/candidateimages"
	"github.com/gardener/gardener-gdc-ci/integration/pkg/config"
	releaseConfig "github.com/gardener/gardener-gdc-ci/integration/pkg/config/release"
	"github.com/gardener/gardener-gdc-ci/integration/pkg/gardener"
)

var (
	releaseConfigurationFilePath = flag.String("release-configuration-file-path", "", "the path to the release configuration file")
	gardenerArtifactsVersion     = flag.String("gardener-artifacts-version", "", "The version string for Gardener artifacts")
	mcmArtifactsVersion          = flag.String("mcm-artifacts-version", "", "The version string for machine-controller-manager-provider-gdc artifacts")
	ccmArtifactsVersion          = flag.String("ccm-artifacts-version", "", "The version string for cloud-provider-gdc artifacts")
)

const (
	pollInterval = 15 * time.Second
	pollTimeout  = 5 * time.Minute
)

// TestVerifyCandidateImages checks that admission-gdch, provider-gdch (runtime and seed),
// cloud-controller-manager, and machine-controller-manager-provider-gdch are all running
// the expected candidate images from this release pipeline run.
func TestVerifyCandidateImages(t *testing.T) {
	if *releaseConfigurationFilePath == "" {
		t.Fatal("--release-configuration-file-path must be set")
	}
	if *gardenerArtifactsVersion == "" {
		t.Fatal("--gardener-artifacts-version must be set")
	}

	cfg, err := releaseConfig.LoadReleaseTestConfig(
		*releaseConfigurationFilePath,
		*gardenerArtifactsVersion,
		releaseConfig.WithSkipImagePullCredentials(),
	)
	if err != nil {
		t.Fatalf("failed to load release configuration: %v", err)
	}
	if cfg.GDCClient != nil {
		defer cfg.GDCClient.Cleanup()
	}
	if cfg.RuntimeClusterClient == nil {
		t.Fatal("runtime cluster client is nil in loaded release configuration")
	}
	if cfg.TestShoot == nil {
		t.Fatal("test shoot configuration is nil in loaded release configuration")
	}

	ctx := context.Background()
	seedClient, err := newSeedClient(ctx, cfg)
	if err != nil {
		t.Fatalf("failed to create seed client: %v", err)
	}

	controlPlaneNamespace := fmt.Sprintf("shoot--%s--%s", cfg.TestShoot.Namespace, cfg.TestShoot.Name)
	expected, err := candidateimages.Expected(candidateimages.Options{
		Registry:                   releaseConfig.CandidateRegistryURL(),
		ExtensionTag:               *gardenerArtifactsVersion,
		MCMTag:                     *mcmArtifactsVersion,
		CCMTag:                     *ccmArtifactsVersion,
		ShootControlPlaneNamespace: controlPlaneNamespace,
	})
	if err != nil {
		t.Fatalf("invalid candidate image expectations: %v", err)
	}

	var (
		observed   []candidateimages.ObservedContainer
		lastErr    error
		lastErrMsg string
	)

	err = wait.PollUntilContextTimeout(ctx, pollInterval, pollTimeout, true, func(ctx context.Context) (bool, error) {
		var pods []corev1.Pod

		for _, ns := range []string{candidateimages.GardenNamespace, candidateimages.RuntimeExtensionNamespace} {
			podList := &corev1.PodList{}
			if listErr := cfg.RuntimeClusterClient.List(ctx, podList, client.InNamespace(ns)); listErr != nil {
				lastErr = fmt.Errorf("failed to list pods in runtime namespace %s: %w", ns, listErr)
				logIfChanged(t, &lastErrMsg, lastErr.Error())
				return false, nil
			}
			pods = append(pods, podList.Items...)
		}

		nsList := &corev1.NamespaceList{}
		if listErr := seedClient.List(ctx, nsList); listErr != nil {
			lastErr = fmt.Errorf("failed to list namespaces on Seed cluster: %w", listErr)
			logIfChanged(t, &lastErrMsg, lastErr.Error())
			return false, nil
		}

		seedNamespaces := []string{controlPlaneNamespace}
		for _, ns := range nsList.Items {
			if strings.HasPrefix(ns.Name, candidateimages.SeedExtensionNamespacePrefix) {
				seedNamespaces = append(seedNamespaces, ns.Name)
			}
		}
		sort.Strings(seedNamespaces)

		for _, ns := range seedNamespaces {
			podList := &corev1.PodList{}
			if listErr := seedClient.List(ctx, podList, client.InNamespace(ns)); listErr != nil {
				lastErr = fmt.Errorf("failed to list pods in Seed namespace %s: %w", ns, listErr)
				logIfChanged(t, &lastErrMsg, lastErr.Error())
				return false, nil
			}
			pods = append(pods, podList.Items...)
		}

		verified, verifyErr := candidateimages.Verify(expected, pods)
		if verifyErr != nil {
			lastErr = verifyErr
			logIfChanged(t, &lastErrMsg, verifyErr.Error())
			return false, nil
		}

		observed = verified
		return true, nil
	})
	if err != nil {
		t.Fatalf("Timeout waiting for candidate component images to match expected tags (%v): %v", err, lastErr)
	}

	for _, obs := range observed {
		t.Logf("Verified %s: %s/%s (%s) -> %s (imageID=%s)",
			obs.ComponentName, obs.Namespace, obs.PodName, obs.ContainerName, obs.Image, obs.ImageID)
	}
}

func logIfChanged(t *testing.T, last *string, msg string) {
	t.Helper()
	if msg != *last {
		*last = msg
		t.Logf("%s (retrying...)", msg)
	}
}

// newSeedClient returns a client for the cluster that hosts the Seed.
func newSeedClient(ctx context.Context, cfg *config.ReleaseTestConfig) (client.Client, error) {
	if cfg.Seed == nil || cfg.Seed.HostCluster == nil {
		return nil, fmt.Errorf("no valid Seed cluster configuration found")
	}
	if cfg.Seed.HostCluster.UserClusterClient != nil {
		return cfg.Seed.HostCluster.UserClusterClient, nil
	}
	hostShoot := cfg.Seed.HostCluster.Shoot
	if hostShoot == nil || hostShoot.VirtualGarden == nil {
		return nil, fmt.Errorf("no valid Seed cluster configuration found")
	}
	hostShootKey := client.ObjectKey{Name: hostShoot.Name, Namespace: hostShoot.Namespace}
	clients, err := gardener.NewShootClient(ctx, hostShoot.VirtualGarden.Client, hostShootKey)
	if err != nil {
		return nil, err
	}
	return clients.WatchClient, nil
}
