-- 임신 종료 종류를 pregnancies에 저장하고, 종료 신청 테이블(pregnancy_end_requests, pregnancy_closures)을 제거합니다.
-- create_all은 기존 테이블에 컬럼을 추가하지 않으므로, 서버를 새 코드로 켜기 전에 직접 적용해야 합니다.
-- 이미 저장된 종료 신청(검토중·반려·취소 포함)은 삭제됩니다. 수락(ACCEPT)된 종류만 임신으로 옮깁니다.
ALTER TABLE pregnancies ADD COLUMN IF NOT EXISTS pregnancy_end_outcome VARCHAR(40);

-- 태아별 종료 종류를 임신 하나로 합칩니다. 쌍둥이는 한 명이라도 출산이면 출산(만삭 > 조산 > 유산 순)으로 봅니다.
DO $$
BEGIN
    IF to_regclass('public.pregnancy_end_requests') IS NOT NULL THEN
        UPDATE pregnancies p
        SET pregnancy_end_outcome = o.outcome
        FROM (
            SELECT f.pregnancy_id,
                   CASE
                       WHEN bool_or(r.preg_end_request_outcome = 'FULLTERM') THEN 'FULLTERM'
                       WHEN bool_or(r.preg_end_request_outcome = 'PREMATUREBIRTH') THEN 'PREMATUREBIRTH'
                       WHEN bool_or(r.preg_end_request_outcome = 'ABORTION') THEN 'ABORTION'
                   END AS outcome
            FROM pregnancy_end_requests r
            JOIN fetuses f ON f.id = r.fetus_id
            WHERE r.preg_end_request_status = 'ACCEPT'
            GROUP BY f.pregnancy_id
        ) o
        WHERE p.id = o.pregnancy_id
          AND p.pregnancy_status = 'BIRTH'
          AND p.pregnancy_end_outcome IS NULL;
    END IF;
END $$;

DROP TABLE IF EXISTS pregnancy_end_requests;
DROP TABLE IF EXISTS pregnancy_closures;
