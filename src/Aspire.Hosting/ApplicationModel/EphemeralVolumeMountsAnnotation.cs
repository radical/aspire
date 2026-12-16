// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

namespace Aspire.Hosting.ApplicationModel;

internal sealed class EphemeralVolumeMountsAnnotation(Action<IResourceCollection> apply, HashSet<string> convertedSources) : IResourceAnnotation
{
    public void Apply(IResourceCollection resources) => apply(resources);

    public HashSet<string> ConvertedSources { get; } = convertedSources;
}
