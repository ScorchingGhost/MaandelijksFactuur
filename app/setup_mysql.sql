CREATE DATABASE IF NOT EXISTS maandelijksfactuur
    CHARACTER SET utf8mb4;

CREATE USER IF NOT EXISTS 'maandelijksfactuur'@'127.0.0.1'
    IDENTIFIED BY 'CHOOSE_A_NEW_PASSWORD';
ALTER USER 'maandelijksfactuur'@'127.0.0.1'
    IDENTIFIED BY 'CHOOSE_A_NEW_PASSWORD';

CREATE USER IF NOT EXISTS 'maandelijksfactuur'@'localhost'
    IDENTIFIED BY 'CHOOSE_A_NEW_PASSWORD';
ALTER USER 'maandelijksfactuur'@'localhost'
    IDENTIFIED BY 'CHOOSE_A_NEW_PASSWORD';

GRANT SELECT, INSERT, UPDATE, CREATE, REFERENCES
    ON maandelijksfactuur.* TO 'maandelijksfactuur'@'127.0.0.1';
GRANT SELECT, INSERT, UPDATE, CREATE, REFERENCES
    ON maandelijksfactuur.* TO 'maandelijksfactuur'@'localhost';
