import { useTeam } from '../../pages/team/api';
/**
 * UserModal - Create/Edit user modal
 *
 * Modal dialog for creating new users or editing existing users within a tenant.
 */

import { useState } from 'react';
import { Icon } from '../common/Icon';
import './UserModal.css';

type UserRole = 'admin' | 'analyst' | 'viewer';

interface TenantUser {
  id: string;
  email: string;
  display_name: string | null;
  role: UserRole;
  tenant_id: string;
  is_active: boolean;
  is_superuser: boolean;
  created_at: string;
  last_login: string | null;
}

interface CreateUserData {
  email: string;
  password: string;
  display_name?: string;
  role: string;
}

interface UpdateUserData {
  display_name?: string;
  role?: string;
  is_active?: boolean;
}

interface UserModalProps {
  user?: TenantUser | null;
  onClose: () => void;
  onSave: (data: CreateUserData | UpdateUserData) => Promise<void> | void;
}

export function UserModal({ user, onClose, onSave }: UserModalProps) {
  const isEdit = !!user;
  const { status } = useTeam();
  const owner = !!user?.is_superuser;

  const [email, setEmail] = useState(user?.email || '');
  const [password, setPassword] = useState('');
  const [displayName, setDisplayName] = useState(user?.display_name || '');
  const [role, setRole] = useState<UserRole>(user?.role || 'viewer');
  const [isActive, setIsActive] = useState(user?.is_active ?? true);
  const [saving, setSaving] = useState(false);
  const [errors, setErrors] = useState<Record<string, string>>({});

  const validate = () => {
    const newErrors: Record<string, string> = {};

    if (!isEdit) {
      if (!email) {
        newErrors.email = 'Email is required';
      } else if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
        newErrors.email = 'Invalid email format';
      }

      if (!password) {
        newErrors.password = 'Password is required';
      } else if (Array.from(password).length < 12) {
        newErrors.password = 'Password must be at least 12 characters';
      }
    }

    setErrors(newErrors);
    return Object.keys(newErrors).length === 0;
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();

    if (!validate()) return;

    setSaving(true);
    try {
      if (isEdit) {
        await onSave({
          display_name: displayName || undefined,
          ...(owner ? {} : { role, is_active: isActive }),
        });
      } else {
        await onSave({
          email,
          password,
          display_name: displayName || undefined,
          role,
        });
      }
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="modal-overlay" onClick={onClose}>
      <div className="user-modal" onClick={(e) => e.stopPropagation()}>
        <div className="modal-header">
          <h2>
            <Icon name={isEdit ? 'UserCog' : 'UserPlus'} size={20} />
            {isEdit ? 'Edit User' : 'Add New User'}
          </h2>
          <button className="icon-btn" onClick={onClose} type="button">
            <Icon name="X" size={20} />
          </button>
        </div>

        <form onSubmit={handleSubmit} className="modal-content">
          {/* Email - only for create */}
          {!isEdit && (
            <div className="form-group">
              <label htmlFor="user-email">
                Email Address <span className="required">*</span>
              </label>
              <input
                id="user-email"
                type="email"
                value={email}
                onChange={(e) => setEmail(e.target.value)}
                placeholder="user@example.com"
                autoFocus
                className={errors.email ? 'error' : ''}
              />
              {errors.email && (
                <span className="error-message">{errors.email}</span>
              )}
            </div>
          )}

          {/* Email display for edit */}
          {isEdit && (
            <div className="form-group">
              <label>Email Address</label>
              <div className="readonly-field">
                <Icon name="Mail" size={16} />
                {user.email}
              </div>
            </div>
          )}

          {/* Password - only for create */}
          {!isEdit && (
            <div className="form-group">
              <label htmlFor="user-password">
                Password <span className="required">*</span>
              </label>
              <input
                id="user-password"
                type="password"
                autoComplete="new-password"
                minLength={12}
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="Minimum 12 characters"
                className={errors.password ? 'error' : ''}
              />
              {errors.password && (
                <span className="error-message">{errors.password}</span>
              )}
            </div>
          )}

          {/* Display Name */}
          <div className="form-group">
            <label htmlFor="user-display-name">Display Name</label>
            <input
              id="user-display-name"
              type="text"
              value={displayName}
              onChange={(e) => setDisplayName(e.target.value)}
              placeholder="John Doe"
            />
            <span className="form-hint">
              Optional. If not set, email username will be used.
            </span>
          </div>

          {/* Role */}
          <div className="form-group">
            <label htmlFor="user-role">Role</label>
            <select
              id="user-role"
              disabled={owner}
              value={role}
              onChange={(e) => setRole(e.target.value as UserRole)}
            >
              <option value="viewer">Viewer</option>
              <option value="analyst">Analyst</option>
              <option value="admin">Admin</option>
            </select>
            {owner ? <p>Installation owner. The role and active status cannot be changed here.</p>
              : status.enabled ? <div className="role-descriptions">
                {role === 'admin' && <p role="alert">Admins have casework access to every active project and can manage assignments. Only the installation owner manages accounts and settings.</p>}
                {role === 'analyst' && <p>Analysts can work in assigned projects and delegate read access to supervised viewers.</p>}
                {role === 'viewer' && <p>Viewers can read only the projects delegated by their supervising analyst.</p>}
                {user && (role !== user.role || (user.is_active && !isActive)) && (
                  <p role="alert">Saving removes this account’s team assignments, supervision links and dependent delegations. This ends active sign-ins. You must grant access again if needed.</p>
                )}
              </div>
              : <div className="role-descriptions">
                <p>Shared access covers Templates, Letters, Reports and Packets.</p>
                {role === 'admin' && <p>Admins can manage organization users and shared records. If you enable project teams, admins gain access to every active project.</p>}
                {role === 'analyst' && <p>Analysts can read and write shared records.</p>}
                {role === 'viewer' && <p>Viewers have read-only access to shared records.</p>}
              </div>}
          </div>

          {/* Active Status - only for edit */}
          {isEdit && (
            <div className="form-group">
              <label className="toggle-label">
                <span className="toggle-text">
                  Account Status
                </span>
                <div className="toggle-switch">
                  <input
                    type="checkbox"
                    checked={isActive}
                    disabled={owner}
                    onChange={(e) => setIsActive(e.target.checked)}
                  />
                  <span className="toggle-slider"></span>
                </div>
                <span className={`toggle-status ${isActive ? 'active' : 'inactive'}`}>
                  {isActive ? 'Active' : 'Inactive'}
                </span>
              </label>
              <span className="form-hint">
                {user?.is_superuser ? 'The installation owner must remain an active administrator.'
                  : 'Role changes and deactivation end all sign-ins for this account. Saved data is preserved.'}
              </span>
            </div>
          )}

          <div className="modal-actions">
            <button
              type="button"
              className="btn btn-secondary"
              onClick={onClose}
              disabled={saving}
            >
              Cancel
            </button>
            <button
              type="submit"
              className="btn btn-primary"
              disabled={saving}
            >
              {saving ? (
                <>
                  <Icon name="Loader2" size={16} className="spin" />
                  Saving...
                </>
              ) : isEdit ? (
                <>
                  <Icon name="Check" size={16} />
                  Save Changes
                </>
              ) : (
                <>
                  <Icon name="UserPlus" size={16} />
                  Create User
                </>
              )}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}
