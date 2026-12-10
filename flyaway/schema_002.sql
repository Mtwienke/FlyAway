ALTER TABLE observations ADD COLUMN verification_status TEXT CHECK(
    verification_status IN ('VERIFIED','PARTIALLY_VERIFIED','INDICATIVE','UNVERIFIED')
);
PRAGMA user_version=2;
