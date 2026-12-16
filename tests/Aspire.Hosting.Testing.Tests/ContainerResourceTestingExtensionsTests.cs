// Licensed to the .NET Foundation under one or more agreements.
// The .NET Foundation licenses this file to you under the MIT license.

using Xunit;

#pragma warning disable ASPIRETESTING002 // Exercises experimental anonymous volume isolation.

namespace Aspire.Hosting.Testing.Tests;

public class ContainerResourceTestingExtensionsTests
{
    [Fact]
    public void ReplacesOnlyNamedVolumesAndPreservesAnnotationOrder()
    {
        using var builder = DistributedApplicationTestingBuilder.Create();
        var container = builder.AddContainer("sql", "test-image");
        var bind = new ContainerMountAnnotation(builder.AppHostDirectory, "/bind", ContainerMountType.BindMount, true);
        var anonymous = new ContainerMountAnnotation(null, "/anonymous", ContainerMountType.Volume, false);
        container.WithAnnotation(bind)
            .WithVolume("database", "/db")
            .WithAnnotation(anonymous)
            .WithVolume("backup", "/backup");

        Assert.Same(container, container.WithEphemeralVolumes());

        Assert.Collection(container.Resource.Annotations.OfType<ContainerMountAnnotation>(),
            mount => Assert.Same(bind, mount),
            mount => AssertAnonymous(mount, "/db"),
            mount => Assert.Same(anonymous, mount),
            mount => AssertAnonymous(mount, "/backup"));

        static void AssertAnonymous(ContainerMountAnnotation mount, string target)
        {
            Assert.Equal(ContainerMountType.Volume, mount.Type);
            Assert.Equal(target, mount.Target);
            Assert.Null(mount.Source);
            Assert.False(mount.IsReadOnly);
        }
    }

    [Fact]
    public void RejectsPersistentContainersUntilSessionLifetimeIsSelected()
    {
        using var builder = DistributedApplicationTestingBuilder.Create();
        var container = builder.AddContainer("sql", "test-image").WithVolume("db", "/db").WithLifetime(ContainerLifetime.Persistent);

        var exception = Assert.Throws<InvalidOperationException>(() => container.WithEphemeralVolumes());
        Assert.Contains("WithLifetime(ContainerLifetime.Session)", exception.Message);

        container.WithLifetime(ContainerLifetime.Session).WithEphemeralVolumes();
        Assert.Null(Assert.Single(container.Resource.Annotations.OfType<ContainerMountAnnotation>()).Source);
    }

    [Fact]
    public void RejectsReadOnlyNamedVolumeWithoutReplacingEarlierMounts()
    {
        using var builder = DistributedApplicationTestingBuilder.Create();
        var container = builder.AddContainer("sql", "test-image")
            .WithVolume("database", "/db")
            .WithVolume("seed", "/seed", isReadOnly: true);

        var exception = Assert.Throws<InvalidOperationException>(() => container.WithEphemeralVolumes());
        Assert.Contains("seed", exception.Message);
        Assert.Contains("read-only", exception.Message);
        Assert.Equal(["database", "seed"], container.Resource.Annotations.OfType<ContainerMountAnnotation>().Select(mount => mount.Source));
    }

    [Fact]
    public void RejectsNamedVolumeSharedWithAnotherResource()
    {
        using var builder = DistributedApplicationTestingBuilder.Create();
        var container = builder.AddContainer("sql", "test-image").WithVolume("database", "/db");
        builder.AddContainer("backup", "test-image").WithVolume("database", "/input");

        var exception = Assert.Throws<InvalidOperationException>(() => container.WithEphemeralVolumes());
        Assert.Contains("database", exception.Message);
        Assert.Contains("backup", exception.Message);
        Assert.Equal("database", Assert.Single(container.Resource.Annotations.OfType<ContainerMountAnnotation>()).Source);
    }
}
