# Forward upgrade guide

Conservative stop/migrate/start procedure for the first stable release. Mixed-version
rolling upgrades are not supported. Backward migration compatibility is not promised.

This release resets the package migration history. It supports only new databases;
do not run it against a database created with an earlier migration chain.

## Stored configuration

Harness configuration is validated strictly. Stored configurations that include
unknown fields fail validation and must be deleted or recreated before
upgrading. There is no compatibility migration.

## Procedure

1. Read the target [`SUPPORTED_HARNESSES.md`](../SUPPORTED_HARNESSES.md) and release notes.
   Verify provider versions and platform rows before changing the package.
2. Back up the relational database and retain the currently installed artifact and
   host configuration. Create a new empty database for this release; restore only
   configuration that has been independently validated for the new installation.
3. Stop the old proxy container gracefully (`docker stop`, or `make backend-stop`)
   and verify it is no longer ready (`/api/v1/ready` fails closed or the container
   is gone).
4. Build or pull the exact new `tth-proxy` image (`TAG=<tag> docker buildx bake
   proxy`), and rebuild the split and gateway images (`deploy/build-splits.sh <tag>`).
5. Start the new container. Its `serve` command runs the migrations against the
   new database once before it serves; the package itself never runs them
   automatically. To run them alone first:

   ```bash
   docker run --rm <the same mounts and variables> tth-proxy:<tag> manage migrate
   ```

6. Wait for `/api/v1/ready`, probe configured harnesses, and run a harmless
   owner-scoped smoke conversation before restoring traffic.
7. Run the externally scheduled retention command only after the upgraded service is healthy:

   ```bash
   docker exec tth /app/deploy/proxy-entrypoint.sh manage talktoharnesses_cleanup --dry-run
   docker exec tth /app/deploy/proxy-entrypoint.sh manage talktoharnesses_cleanup
   ```

   Owner policies, exemptions, ranked search, and transcript portability are
   documented in [`search-retention-transcripts.md`](search-retention-transcripts.md).

## Rollback

After a forward migration, rollback means:

1. Stop the new processes.
2. Restore the pre-upgrade database backup together with the old artifact.
3. Start the previous version.

Do not reverse migrations against production data.
