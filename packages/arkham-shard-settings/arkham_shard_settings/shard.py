"""
Settings Shard - Main Implementation

Provides centralized settings management for ArkhamFrame.
"""

import json
import logging
import math
import uuid
from sqlalchemy import text
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from arkham_frame import ArkhamShard

from .defaults import DEFAULT_SETTINGS, get_default_settings
from .models import (
    Setting,
    SettingCategory,
    SettingsBackup,
    SettingsProfile,
    SettingsValidationResult,
    SettingType,
    ShardSettings,
)

logger = logging.getLogger(__name__)


class SettingsShard(ArkhamShard):
    """
    Settings and configuration management shard.

    Provides centralized management for system settings,
    user preferences, and shard configurations.
    """

    name = "settings"
    version = "0.1.0"
    description = "Application settings and configuration management - controls system behavior, user preferences, and shard configurations"

    def __init__(self):
        super().__init__()
        self._frame = None
        self._db = None
        self._event_bus = None
        self._storage = None

        # Caches
        self._settings_cache: Dict[str, Setting] = {}
        self._profiles_cache: Dict[str, SettingsProfile] = {}

    async def initialize(self, frame) -> None:
        """Initialize the shard with Frame services."""
        self._frame = frame

        # Get required services
        self._db = frame.get_service("database")
        if not self._db:
            raise RuntimeError("Database service required for Settings shard")

        self._event_bus = frame.get_service("events")
        if not self._event_bus:
            raise RuntimeError("Events service required for Settings shard")

        # Get optional services
        self._storage = frame.get_service("storage")
        if not self._storage:
            logger.info("Storage service not available")

        # Initialize database schema
        await self._create_schema()

        # Load default settings
        await self._load_default_settings()

        # Subscribe to events
        await self._event_bus.subscribe("shard.registered", self._on_shard_registered)
        await self._event_bus.subscribe("shard.unregistered", self._on_shard_unregistered)

        # Register self in app state for API access
        if hasattr(frame, "app") and frame.app:
            frame.app.state.settings_shard = self

        logger.info("Settings shard initialized")

    async def shutdown(self) -> None:
        """Clean up resources."""
        if self._event_bus:
            try:
                await self._event_bus.unsubscribe("shard.registered", self._on_shard_registered)
                await self._event_bus.unsubscribe("shard.unregistered", self._on_shard_unregistered)
            except Exception as e:
                logger.warning(f"Error unsubscribing from events: {e}")

        # Clear caches
        self._settings_cache.clear()
        self._profiles_cache.clear()

        self._db = None
        self._event_bus = None
        self._storage = None
        self._frame = None

        logger.info("Settings shard shut down")

    def get_routes(self):
        """Return the API router."""
        from .api import router
        return router

    # === Public API ===

    async def get_setting(self, key: str) -> Optional[Setting]:
        """
        Get a setting by key.

        Args:
            key: Setting key (e.g., "appearance.theme")

        Returns:
            Setting object or None if not found
        """
        if not self._db:
            raise RuntimeError("Shard not initialized")

        # Query database - settings can be tenant-specific or global (NULL tenant_id)
        tenant_id = self.get_tenant_id_or_none()
        if tenant_id:
            row = await self._db.fetch_one(
                "SELECT * FROM arkham_settings WHERE key = :key AND (tenant_id = :tenant_id OR tenant_id IS NULL)",
                {"key": key, "tenant_id": str(tenant_id)}
            )
        else:
            row = await self._db.fetch_one(
                "SELECT * FROM arkham_settings WHERE key = :key AND tenant_id IS NULL",
                {"key": key}
            )

        if row:
            setting = self._row_to_setting(row)
            self._settings_cache[key] = setting
            return setting

        return None

    async def update_setting(
        self,
        key: str,
        value: Any,
        validate: bool = True
    ) -> Optional[Setting]:
        """
        Update a setting value.

        Args:
            key: Setting key
            value: New value
            validate: Whether to validate before saving

        Returns:
            Updated Setting or None if not found
        """
        if not self._db:
            raise RuntimeError("Shard not initialized")

        # Get existing setting
        existing = await self.get_setting(key)
        if not existing:
            return None

        # Check if readonly
        if existing.is_readonly:
            raise ValueError(f"Setting {key} is read-only")

        if key == "llm.endpoint" and value != "":
            self._frame.config.validate_llm_endpoint(value)

        # Validate if requested
        if validate:
            validation = await self.validate_setting(key, value)
            if not validation.is_valid:
                raise ValueError(f"Invalid value: {validation.errors}")
            value = validation.coerced_value

        old_value = existing.value
        tenant_id = self.get_tenant_id_or_none()

        # Update in database
        if tenant_id:
            await self._db.execute(
                """
                UPDATE arkham_settings
                SET value = :value, modified_at = :modified_at
                WHERE key = :key AND (tenant_id = :tenant_id OR tenant_id IS NULL)
                """,
                {
                    "key": key,
                    "value": json.dumps(value),
                    "modified_at": datetime.utcnow(),
                    "tenant_id": str(tenant_id),
                }
            )
        else:
            await self._db.execute(
                """
                UPDATE arkham_settings
                SET value = :value, modified_at = :modified_at
                WHERE key = :key
                """,
                {
                    "key": key,
                    "value": json.dumps(value),
                    "modified_at": datetime.utcnow(),
                }
            )

        # Record change in history
        await self._db.execute(
            """
            INSERT INTO arkham_settings_changes (setting_key, old_value, new_value, tenant_id)
            VALUES (:key, :old_value, :new_value, :tenant_id)
            """,
            {
                "key": key,
                "old_value": json.dumps(old_value),
                "new_value": json.dumps(value),
                "tenant_id": str(tenant_id) if tenant_id else None,
            }
        )

        # Invalidate cache
        if key in self._settings_cache:
            del self._settings_cache[key]

        # Refetch updated setting
        updated = await self.get_setting(key)

        # Emit event
        if self._event_bus and updated:
            await self._event_bus.emit("settings.setting.updated", {
                "key": key,
                "old_value": old_value,
                "new_value": value,
                "requires_restart": updated.requires_restart,
            }, "settings")

        return updated

    async def reset_setting(self, key: str) -> Optional[Setting]:
        """
        Reset a setting to its default value.

        Args:
            key: Setting key

        Returns:
            Reset Setting or None if not found
        """
        if not self._db:
            raise RuntimeError("Shard not initialized")

        # Get existing setting
        existing = await self.get_setting(key)
        if not existing:
            return None

        if existing.is_readonly:
            raise ValueError(f"Setting {key} is read-only")

        # Reset to default value
        return await self.update_setting(key, existing.default_value, validate=False)

    async def get_category_settings(self, category: str) -> List[Setting]:
        """
        Get all settings in a category.

        Args:
            category: Category name

        Returns:
            List of settings in the category
        """
        if not self._db:
            raise RuntimeError("Shard not initialized")

        tenant_id = self.get_tenant_id_or_none()
        if tenant_id:
            rows = await self._db.fetch_all(
                """
                SELECT * FROM arkham_settings
                WHERE category = :category AND is_hidden = FALSE
                AND (tenant_id = :tenant_id OR tenant_id IS NULL)
                ORDER BY display_order
                """,
                {"category": category, "tenant_id": str(tenant_id)}
            )
        else:
            rows = await self._db.fetch_all(
                """
                SELECT * FROM arkham_settings
                WHERE category = :category AND is_hidden = FALSE
                ORDER BY display_order
                """,
                {"category": category}
            )

        settings = [self._row_to_setting(row) for row in rows]

        # Update cache
        for setting in settings:
            self._settings_cache[setting.key] = setting

        return settings

    async def get_all_settings(
        self,
        category: Optional[str] = None,
        search: Optional[str] = None,
        modified_only: bool = False
    ) -> List[Setting]:
        """
        Get all settings with optional filtering.

        Args:
            category: Filter by category
            search: Search in key/label
            modified_only: Only return modified settings

        Returns:
            List of settings
        """
        if not self._db:
            raise RuntimeError("Shard not initialized")

        # Build query with filters
        query = "SELECT * FROM arkham_settings WHERE is_hidden = FALSE"
        params: Dict[str, Any] = {}

        tenant_id = self.get_tenant_id_or_none()
        if tenant_id:
            query += " AND (tenant_id = :tenant_id OR tenant_id IS NULL)"
            params["tenant_id"] = str(tenant_id)

        if not tenant_id:
            query += " AND tenant_id IS NULL"

        if category:
            query += " AND category = :category"
            params["category"] = category

        if search:
            query += " AND (key ILIKE :search OR label ILIKE :search)"
            params["search"] = f"%{search}%"

        if modified_only:
            query += " AND value != default_value"

        query += " ORDER BY category, display_order"

        rows = await self._db.fetch_all(query, params)

        settings = [self._row_to_setting(row) for row in rows]

        # Update cache
        for setting in settings:
            self._settings_cache[setting.key] = setting

        return settings

    async def update_category_settings(
        self,
        category: str,
        settings: Dict[str, Any]
    ) -> List[Setting]:
        """
        Bulk update settings in a category.

        Args:
            category: Category name
            settings: Dict of key-value pairs

        Returns:
            List of updated settings
        """
        if not self._db:
            raise RuntimeError("Shard not initialized")

        updated = await self.apply_settings(settings, category=category)
        if self._event_bus:
            await self._event_bus.emit("settings.category.updated", {
                "category": category, "count": len(updated),
            }, "settings")
        return updated

    async def validate_setting(self, key: str, value: Any) -> SettingsValidationResult:
        """
        Validate a setting value.

        Args:
            key: Setting key
            value: Value to validate

        Returns:
            Validation result
        """
        errors: List[str] = []
        warnings: List[str] = []
        coerced_value = value

        # Get setting metadata
        setting = await self.get_setting(key)
        if not setting:
            return SettingsValidationResult(
                is_valid=False,
                errors=[f"Setting not found: {key}"],
                coerced_value=value
            )

        # Type coercion and validation based on data_type
        data_type = setting.data_type

        if data_type == SettingType.BOOLEAN:
            if isinstance(value, str):
                if value.lower() not in ("true", "false", "1", "0", "yes", "no"):
                    errors.append("Value must be a boolean")
                coerced_value = value.lower() in ("true", "1", "yes")
            elif not isinstance(value, bool):
                errors.append("Value must be a boolean")

        elif data_type == SettingType.INTEGER:
            try:
                coerced_value = int(value)
            except (ValueError, TypeError, OverflowError):
                errors.append("Value must be an integer")

        elif data_type == SettingType.FLOAT:
            try:
                coerced_value = float(value)
                if not math.isfinite(coerced_value):
                    errors.append("Value must be finite")
            except (ValueError, TypeError, OverflowError):
                errors.append("Value must be a number")

        elif data_type == SettingType.STRING:
            coerced_value = str(value)

        elif data_type in (SettingType.SELECT, SettingType.MULTISELECT):
            # Validate against options
            if setting.options:
                valid_values = [opt.get("value") for opt in setting.options]
                if data_type == SettingType.SELECT:
                    if value not in valid_values:
                        errors.append(f"Value must be one of: {valid_values}")
                else:
                    if not isinstance(value, list):
                        errors.append("Value must be a list")
                    elif not all(v in valid_values for v in value):
                        errors.append(f"All values must be in: {valid_values}")

        # Validation rules from setting.validation
        validation = setting.validation
        if validation:
            if "min" in validation and isinstance(coerced_value, (int, float)):
                if coerced_value < validation["min"]:
                    errors.append(f"Value must be at least {validation['min']}")

            if "max" in validation and isinstance(coerced_value, (int, float)):
                if coerced_value > validation["max"]:
                    errors.append(f"Value must be at most {validation['max']}")

            if "pattern" in validation and isinstance(coerced_value, str):
                import re
                if not re.match(validation["pattern"], coerced_value):
                    errors.append(f"Value must match pattern: {validation['pattern']}")

        return SettingsValidationResult(
            is_valid=len(errors) == 0,
            errors=errors,
            warnings=warnings,
            coerced_value=coerced_value
        )

    # Portable preferences exclude secrets, installation-specific endpoints and
    # unrecognized keys. The database and the uploaded JSON are both rechecked.
    @staticmethod
    def _portable(setting: Setting) -> bool:
        return (
            setting.key != "llm.endpoint"
            and not (setting.is_readonly or setting.is_hidden)
            and setting.data_type != SettingType.SECRET
        )

    async def portable_settings(self) -> Dict[str, Setting]:
        allowed = {s.key for s in DEFAULT_SETTINGS if self._portable(s)}
        return {s.key: s for s in await self.get_all_settings()
                if s.key in allowed and self._portable(s)}

    async def _validate_values(self, values, available):
        if not isinstance(values, dict):
            raise ValueError("Expected a settings object")
        validated = {}
        for key, value in values.items():
            if key not in available:
                raise ValueError(f"Setting cannot be imported: {key}")
            result = await self.validate_setting(key, value)
            if not result.is_valid:
                raise ValueError(f"Invalid setting: {key}")
            validated[key] = result.coerced_value
        return validated

    async def apply_settings(self, values, *, category=None, merge=True, profiles=None):
        """Validate the whole batch, then persist it and its history together."""
        available = await self.portable_settings()
        if category is not None:
            available = {k: s for k, s in available.items() if s.category.value == category}
        checked = await self._validate_values(values, available)
        if not merge:
            checked = {**{k: s.default_value for k, s in available.items()}, **checked}
        snapshots = []
        for item in profiles or []:
            snapshots.append(await self._new_profile(**item))
        tenant = str(self.get_tenant_id())
        changed = []
        with self._db._engine.begin() as conn:
            for key, value in sorted(checked.items()):
                params = {"tenant": tenant, "key": key, "value": json.dumps(value, allow_nan=False)}
                old = conn.execute(text("""
                    SELECT value FROM arkham_settings WHERE key=:key
                    AND (tenant_id=:tenant OR tenant_id IS NULL)
                    AND NOT is_hidden AND NOT is_readonly AND data_type != 'secret'
                    FOR UPDATE
                """), params).first()
                if old is None:
                    raise ValueError(f"Setting unavailable: {key}")
                if old[0] == value:
                    continue
                conn.execute(text("""
                    UPDATE arkham_settings SET value=:value, modified_at=now() WHERE key=:key
                """), params)
                conn.execute(text("""
                    INSERT INTO arkham_settings_changes (setting_key, tenant_id, old_value, new_value)
                    VALUES (:key, :tenant, :old, :value)
                """), {**params, "old": json.dumps(old[0])})
                changed.append((key, old[0], value))
            for profile in snapshots:
                self._insert_profile(conn, profile, "profile")
        self._settings_cache.clear()
        for key, old, new in changed:
            await self._event_bus.emit("settings.setting.updated", {
                "key": key, "old_value": old, "new_value": new,
                "requires_restart": available[key].requires_restart,
            }, "settings")
        return [await self.get_setting(key) for key in checked]

    async def _snapshots(self, kind, snapshot_id=None):
        query = """
            SELECT id, name, description, settings, created_at, updated_at, is_default, is_builtin
            FROM arkham_settings_profiles WHERE kind=:kind AND tenant_id=:tenant
        """
        params = {"tenant": str(self.get_tenant_id()), "kind": kind}
        if snapshot_id is not None:
            query += " AND id=:id"
            params["id"] = snapshot_id
        rows = await self._db.fetch_all(query + " ORDER BY created_at DESC, id", params)
        return [SettingsProfile(**row) for row in rows]

    async def _new_profile(self, name, description="", settings=None):
        if not name.strip() or len(name) > 100:
            raise ValueError("A name of 1 to 100 characters is required")
        available = await self.portable_settings()
        if settings is None:
            settings = {k: s.value for k, s in available.items()}
        return SettingsProfile(
            id=str(uuid.uuid4()), name=name, description=description,
            settings=await self._validate_values(settings, available),
        )

    def _insert_profile(self, conn, profile, kind):
        conn.execute(text("""
            INSERT INTO arkham_settings_profiles
                (id, tenant_id, kind, name, description, settings, created_at, updated_at)
            VALUES (:id, :tenant, :kind, :name, :description, :settings, :created, :updated)
        """), {
            "id": profile.id, "tenant": str(self.get_tenant_id()), "kind": kind,
            "name": profile.name, "description": profile.description,
            "settings": json.dumps(profile.settings, allow_nan=False),
            "created": profile.created_at, "updated": profile.updated_at,
        })

    async def _delete_snapshot(self, snapshot_id, kind):
        return bool(await self._db.execute_affected("""
            DELETE FROM arkham_settings_profiles
            WHERE id=:id AND tenant_id=:tenant AND kind=:kind AND NOT is_builtin
        """, {"id": snapshot_id, "tenant": str(self.get_tenant_id()), "kind": kind}))

    async def list_profiles(self):
        return await self._snapshots("profile")

    async def get_profile(self, profile_id):
        return next(iter(await self._snapshots("profile", profile_id)), None)

    async def create_profile(self, name, description="", settings=None):
        profile = await self._new_profile(name, description, settings)
        with self._db._engine.begin() as conn:
            self._insert_profile(conn, profile, "profile")
        return profile

    async def update_profile(self, profile_id, name, description="", settings=None):
        profile = await self.get_profile(profile_id)
        if not profile or profile.is_builtin:
            return None
        if settings is None:
            settings = profile.settings
        updated = await self._new_profile(name, description, settings)
        await self._db.execute("""
            UPDATE arkham_settings_profiles
            SET name=:name, description=:description, settings=:settings, updated_at=now()
            WHERE id=:id AND tenant_id=:tenant AND kind='profile' AND NOT is_builtin
        """, {"id": profile_id, "tenant": str(self.get_tenant_id()), "name": name,
              "description": description, "settings": json.dumps(updated.settings, allow_nan=False)})
        return await self.get_profile(profile_id)

    async def apply_profile(self, profile_id):
        profile = await self.get_profile(profile_id)
        if not profile:
            return False
        await self.apply_settings(profile.settings)
        await self._event_bus.emit("settings.profile.applied", {"profile_id": profile_id}, "settings")
        return True

    async def delete_profile(self, profile_id):
        return await self._delete_snapshot(profile_id, "profile")

    @staticmethod
    def _backup(profile):
        return SettingsBackup(
            id=profile.id, name=profile.name, description=profile.description,
            settings_count=len(profile.settings), created_at=profile.created_at,
            file_size=len(json.dumps(profile.settings).encode("utf8")), includes_shards=False,
        )

    async def create_backup(self, name="", description=""):
        profile = await self._new_profile(name or datetime.utcnow().strftime("backup_%Y%m%d_%H%M%S"), description)
        with self._db._engine.begin() as conn:
            self._insert_profile(conn, profile, "backup")
        await self._event_bus.emit("settings.backup.created", {"backup_id": profile.id}, "settings")
        return self._backup(profile)

    async def list_backups(self):
        return [self._backup(p) for p in await self._snapshots("backup")]

    async def get_backup(self, backup_id):
        rows = await self._snapshots("backup", backup_id)
        return self._backup(rows[0]) if rows else None

    async def restore_backup(self, backup_id):
        rows = await self._snapshots("backup", backup_id)
        if not rows:
            return False
        await self.apply_settings(rows[0].settings)
        await self._event_bus.emit("settings.backup.restored", {"backup_id": backup_id}, "settings")
        return True

    async def delete_backup(self, backup_id):
        return await self._delete_snapshot(backup_id, "backup")

    # === Shard Settings ===

    async def get_shard_settings(self, shard_name: str) -> Optional[ShardSettings]:
        """Get settings for a specific shard."""
        if not self._db:
            raise RuntimeError("Shard not initialized")

        return None

    async def update_shard_settings(
        self,
        shard_name: str,
        settings: Dict[str, Any]
    ) -> Optional[ShardSettings]:
        """Update settings for a specific shard."""
        if not self._db:
            raise RuntimeError("Shard not initialized")

        return None

    async def reset_shard_settings(self, shard_name: str) -> bool:
        """Reset shard settings to defaults."""
        if not self._db:
            raise RuntimeError("Shard not initialized")

        return False

    async def _create_schema(self) -> None:
        """Create database schema for settings."""
        # Create settings table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_settings (
                key TEXT PRIMARY KEY,
                value JSONB NOT NULL,
                default_value JSONB NOT NULL,
                category TEXT NOT NULL,
                data_type TEXT NOT NULL,
                label TEXT NOT NULL,
                description TEXT DEFAULT '',
                validation JSONB DEFAULT '{}',
                options JSONB DEFAULT '[]',
                requires_restart BOOLEAN DEFAULT FALSE,
                is_hidden BOOLEAN DEFAULT FALSE,
                is_readonly BOOLEAN DEFAULT FALSE,
                display_order INTEGER DEFAULT 0,
                modified_at TIMESTAMP,
                modified_by TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Create profiles table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_settings_profiles (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                description TEXT DEFAULT '',
                settings JSONB DEFAULT '{}',
                is_default BOOLEAN DEFAULT FALSE,
                is_builtin BOOLEAN DEFAULT FALSE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                created_by TEXT,
                metadata JSONB DEFAULT '{}'
            )
        """)

        await self._db.execute(
            "ALTER TABLE arkham_settings_profiles ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'profile'"
        )

        # Create change history table for auditing
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS arkham_settings_changes (
                id SERIAL PRIMARY KEY,
                setting_key TEXT NOT NULL,
                old_value JSONB,
                new_value JSONB,
                changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                changed_by TEXT,
                reason TEXT
            )
        """)

        # Create index on category for faster filtering
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arkham_settings_category
            ON arkham_settings(category)
        """)

        # ===========================================
        # Multi-tenancy Migration
        # ===========================================
        await self._db.execute("""
            DO $$
            DECLARE
                tables_to_update TEXT[] := ARRAY[
                    'arkham_settings',
                    'arkham_settings_profiles',
                    'arkham_settings_changes'
                ];
                tbl TEXT;
            BEGIN
                FOREACH tbl IN ARRAY tables_to_update LOOP
                    IF NOT EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_schema = 'public'
                        AND table_name = tbl
                        AND column_name = 'tenant_id'
                    ) THEN
                        EXECUTE format('ALTER TABLE %I ADD COLUMN tenant_id UUID', tbl);
                    END IF;
                END LOOP;
            END $$;
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arkham_settings_tenant
            ON arkham_settings(tenant_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arkham_settings_profiles_tenant
            ON arkham_settings_profiles(tenant_id)
        """)

        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_arkham_settings_changes_tenant
            ON arkham_settings_changes(tenant_id)
        """)

        logger.info("Settings database schema created")

    async def _load_default_settings(self) -> None:
        """Load default settings into database if not exists."""
        # Get set of valid setting keys from defaults
        valid_keys = [setting.key for setting in DEFAULT_SETTINGS]

        # Remove orphaned settings that no longer exist in defaults
        # Build placeholders for the IN clause
        if valid_keys:
            try:
                placeholders = ", ".join(f"'{k}'" for k in valid_keys)
                await self._db.execute(
                    f"DELETE FROM arkham_settings WHERE key NOT IN ({placeholders})"
                )
                logger.debug("Cleaned up orphaned settings")
            except Exception as e:
                logger.warning(f"Failed to clean up orphaned settings: {e}")

        for setting in DEFAULT_SETTINGS:
            # Check if setting already exists
            existing = await self._db.fetch_one(
                "SELECT key FROM arkham_settings WHERE key = :key",
                {"key": setting.key}
            )

            if not existing:
                # Insert new setting
                await self._db.execute(
                    """
                    INSERT INTO arkham_settings (
                        key, value, default_value, category, data_type,
                        label, description, validation, options,
                        requires_restart, is_hidden, is_readonly, display_order
                    ) VALUES (
                        :key, :value, :default_value, :category, :data_type,
                        :label, :description, :validation, :options,
                        :requires_restart, :is_hidden, :is_readonly, :display_order
                    )
                    """,
                    {
                        "key": setting.key,
                        "value": json.dumps(setting.value),
                        "default_value": json.dumps(setting.default_value),
                        "category": setting.category.value,
                        "data_type": setting.data_type.value,
                        "label": setting.label,
                        "description": setting.description,
                        "validation": json.dumps(setting.validation),
                        "options": json.dumps(setting.options),
                        "requires_restart": setting.requires_restart,
                        "is_hidden": setting.is_hidden,
                        "is_readonly": setting.is_readonly,
                        "display_order": setting.order,
                    }
                )
                logger.debug(f"Inserted default setting: {setting.key}")

            # Cache the setting
            self._settings_cache[setting.key] = setting

        logger.info(f"Loaded {len(DEFAULT_SETTINGS)} default settings")

    def _parse_jsonb(self, value: Any, default: Any = None) -> Any:
        """Parse a JSONB field that may be str, dict, list, or None.

        PostgreSQL JSONB with SQLAlchemy may return:
        - Already parsed Python objects (dict, list, bool, int, float)
        - String that IS the value (when JSON string was stored, e.g., "SHATTERED")
        - String that needs parsing (raw JSON, e.g., '{"key": "value"}')
        """
        if value is None:
            return default
        if isinstance(value, (dict, list, bool, int, float)):
            return value
        if isinstance(value, str):
            if not value or value.strip() == "":
                return default
            # Try to parse as JSON first (for complex values)
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                # If it's not valid JSON, it's already the string value
                # (e.g., JSONB stored "SHATTERED" comes back as 'SHATTERED')
                return value
        return default

    def _row_to_setting(self, row: Dict[str, Any]) -> Setting:
        """Convert a database row to a Setting object."""
        # Debug log the raw row
        logger.debug(f"Raw row for {row.get('key')}: value={row.get('value')!r} (type={type(row.get('value')).__name__})")

        # Parse JSONB fields - handle both string and already-parsed formats
        value = self._parse_jsonb(row.get("value"))
        default_value = self._parse_jsonb(row.get("default_value"))
        validation = self._parse_jsonb(row.get("validation"), {})
        options = self._parse_jsonb(row.get("options"), [])


        return Setting(
            key=row["key"],
            value=value,
            default_value=default_value,
            category=SettingCategory(row["category"]),
            data_type=SettingType(row["data_type"]),
            label=row["label"],
            description=row.get("description", ""),
            validation=validation,
            options=options,
            requires_restart=row.get("requires_restart", False),
            is_hidden=row.get("is_hidden", False),
            is_readonly=row.get("is_readonly", False),
            order=row.get("display_order", 0),
            modified_at=row.get("modified_at"),
            modified_by=row.get("modified_by"),
        )

    async def _on_shard_registered(self, event_data: Dict[str, Any]) -> None:
        """Handle shard registration events."""
        shard_name = event_data.get("shard_name")
        logger.debug(f"Shard registered: {shard_name}")
        # Would initialize settings schema for new shard

    async def _on_shard_unregistered(self, event_data: Dict[str, Any]) -> None:
        """Handle shard unregistration events."""
        shard_name = event_data.get("shard_name")
        logger.debug(f"Shard unregistered: {shard_name}")
        # Would clean up shard settings
