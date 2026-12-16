// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using System.Diagnostics.CodeAnalysis;
using System.Globalization;
using Aspire.Hosting.ApplicationModel;
using TestingResources = Aspire.Hosting.Testing.Properties.Resources;

namespace Aspire.Hosting.Testing;

/// <summary>
/// Provides testing extensions for container resources.
/// </summary>
public static class ContainerResourceTestingExtensions
{
    /// <summary>
    /// Replaces the container's named volume mounts with writable anonymous volumes for the test run.
    /// </summary>
    /// <typeparam name="T">The type of container resource.</typeparam>
    /// <param name="builder">The container resource builder.</param>
    /// <returns>The container resource builder.</returns>
    /// <remarks>
    /// Bind mounts and existing anonymous mounts are unchanged. DCP checks the final lifetime and
    /// applies this setting to any named mounts added later before provisioning volumes. Named volumes
    /// are not reused or deleted. DCP and the container runtime manage anonymous volume removal;
    /// data from these volumes does not carry over to the next run.
    /// </remarks>
    /// <exception cref="ArgumentNullException"><paramref name="builder"/> is <see langword="null"/>.</exception>
    /// <exception cref="InvalidOperationException">
    /// The container is persistent, or a named volume is read-only or shared with another resource.
    /// </exception>
    /// <example>
    /// <code lang="csharp">
    /// builder.CreateResourceBuilder&lt;ContainerResource&gt;("sql")
    ///     .WithLifetime(ContainerLifetime.Session)
    ///     .WithEphemeralVolumes();
    /// </code>
    /// </example>
    [Experimental("ASPIRETESTING002", UrlFormat = TestingDiagnostics.UrlFormat)]
    [AspireExportIgnore(Reason = "This extension is for use by .NET test code after AppHost construction.")]
    public static IResourceBuilder<T> WithEphemeralVolumes<T>(this IResourceBuilder<T> builder) where T : ContainerResource
    {
        ArgumentNullException.ThrowIfNull(builder);

        var container = builder.Resource;
        if (container.TryGetLastAnnotation<EphemeralVolumeMountsAnnotation>(out var existingIsolation))
        {
            existingIsolation.Apply(builder.ApplicationBuilder.Resources);
            return builder;
        }

        var convertedSources = new HashSet<string>(StringComparer.Ordinal);
        ApplyEphemeralVolumes(container, builder.ApplicationBuilder.Resources, convertedSources);
        container.Annotations.Add(new EphemeralVolumeMountsAnnotation(
            resources => ApplyEphemeralVolumes(container, resources, convertedSources), convertedSources));
        return builder;
    }

    private static void ApplyEphemeralVolumes(ContainerResource container, IResourceCollection resources, HashSet<string> convertedSources)
    {
        if (container.GetLifetimeType() == Lifetime.Persistent)
        {
            throw new InvalidOperationException(string.Format(CultureInfo.CurrentCulture,
                TestingResources.EphemeralVolumesPersistentContainerExceptionMessage, container.Name));
        }

        var annotations = container.Annotations;
        var replacements = new List<(int Index, string Source, ContainerMountAnnotation Mount)>();
        for (var i = 0; i < annotations.Count; i++)
        {
            if (annotations[i] is not ContainerMountAnnotation { Type: ContainerMountType.Volume, Source: { Length: > 0 } source } mount)
            {
                continue;
            }

            if (mount.IsReadOnly)
            {
                throw new InvalidOperationException(string.Format(CultureInfo.CurrentCulture,
                    TestingResources.EphemeralVolumesReadOnlyExceptionMessage, source, container.Name));
            }

            replacements.Add((i, source, new ContainerMountAnnotation(null, mount.Target, ContainerMountType.Volume, isReadOnly: false)));
        }

        // Preserve the original source names so a resource added later cannot silently break sharing.
        foreach (var source in convertedSources.Concat(replacements.Select(replacement => replacement.Source)).Distinct(StringComparer.Ordinal))
        {
            var otherResource = resources.FirstOrDefault(resource =>
                !ReferenceEquals(resource, container) &&
                ((resource.TryGetLastAnnotation<EphemeralVolumeMountsAnnotation>(out var otherIsolation) && otherIsolation.ConvertedSources.Contains(source)) ||
                 resource.Annotations.OfType<ContainerMountAnnotation>().Any(otherMount =>
                     otherMount.Type == ContainerMountType.Volume && string.Equals(otherMount.Source, source, StringComparison.Ordinal))));
            if (otherResource is not null)
            {
                throw new InvalidOperationException(string.Format(CultureInfo.CurrentCulture,
                    TestingResources.EphemeralVolumesSharedExceptionMessage, source, container.Name, otherResource.Name));
            }
        }

        foreach (var (index, source, mount) in replacements)
        {
            annotations[index] = mount;
            convertedSources.Add(source);
        }
    }
}
