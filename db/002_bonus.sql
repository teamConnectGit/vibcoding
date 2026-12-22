-- Fictional bonus: Sevan's mobile data grows from 30 GB to 35 GB. The fee stays the same.
UPDATE plans SET data_gb = 35 WHERE id = 'sevan' AND data_gb = 30;
