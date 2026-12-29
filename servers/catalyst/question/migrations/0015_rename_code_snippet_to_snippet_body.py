from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('question', '0014_question_correct_value_question_response_type_and_more'),
    ]

    operations = [
        # Guarded: code_snippet only exists on databases where it was added by
        # hand before this migration history caught up (e.g. production). On
        # a schema built purely from migrations, 0011_question_snippet_fields
        # already created the field as snippet_body directly, so there is no
        # code_snippet column to rename — this must be a no-op there.
        migrations.RunSQL(
            sql="""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'questions' AND column_name = 'code_snippet'
                    ) THEN
                        ALTER TABLE questions RENAME COLUMN code_snippet TO snippet_body;
                    END IF;
                END $$;
            """,
            reverse_sql="""
                DO $$
                BEGIN
                    IF EXISTS (
                        SELECT 1 FROM information_schema.columns
                        WHERE table_name = 'questions' AND column_name = 'snippet_body'
                    ) THEN
                        ALTER TABLE questions RENAME COLUMN snippet_body TO code_snippet;
                    END IF;
                END $$;
            """,
        ),
        migrations.RunSQL(
            sql='ALTER TABLE questions DROP COLUMN IF EXISTS has_code_snippet;',
            reverse_sql='ALTER TABLE questions ADD COLUMN IF NOT EXISTS has_code_snippet boolean NOT NULL DEFAULT false;',
        ),
    ]
