"""Keep historical rows in their own namespace until provenance is established."""
from alembic import op
import sqlalchemy as sa

revision = "0f71a0d817ae"
down_revision = "df76c60e99cd"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("places", sa.Column("osm_type", sa.String(12), nullable=False,
                                      server_default="legacy"))
    op.add_column("places", sa.Column("osm_version", sa.BigInteger()))
    op.drop_constraint("places_pkey", "places", type_="primary")
    op.create_primary_key("places_pkey", "places", ["osm_type", "id"])


def downgrade():
    # A downgrade would discard identity/version information for imported rows.
    op.execute("""DO $$ BEGIN
        LOCK TABLE places IN ACCESS EXCLUSIVE MODE;
        IF EXISTS (SELECT 1 FROM places WHERE osm_type <> 'legacy' OR osm_version IS NOT NULL) THEN
            RAISE EXCEPTION 'Cannot downgrade places with typed OSM records';
        END IF;
    END $$""")
    op.drop_constraint("places_pkey", "places", type_="primary")
    op.create_primary_key("places_pkey", "places", ["id"])
    op.drop_column("places", "osm_version")
    op.drop_column("places", "osm_type")
