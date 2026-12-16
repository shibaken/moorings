from django.db import migrations, models
import django.utils.timezone


class Migration(migrations.Migration):

    dependencies = [
        ('mooring', '0175_admissionsbooking_uuid_backfill_and_unique'),
    ]

    operations = [
        migrations.CreateModel(
            name='EmailReportRequest',
            fields=[
                ('id', models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('report_type', models.CharField(choices=[('mooring', 'Mooring'), ('closure', 'Closure'), ('booking', 'Booking'), ('admissions', 'Admissions')], max_length=20)),
                ('file_format', models.CharField(choices=[('excel', 'Excel'), ('csv', 'CSV')], max_length=10)),
                ('max_rows', models.PositiveIntegerField()),
                ('filters', models.JSONField(blank=True, default=dict)),
                ('requested_by_id', models.IntegerField()),
                ('requested_email', models.CharField(max_length=255)),
                ('status', models.SmallIntegerField(choices=[(0, 'Pending'), (1, 'Running'), (2, 'Completed'), (3, 'Failed')], default=0)),
                ('error', models.TextField(blank=True, default='')),
                ('row_count', models.IntegerField(blank=True, null=True)),
                ('created', models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ('started_at', models.DateTimeField(blank=True, null=True)),
                ('finished_at', models.DateTimeField(blank=True, null=True)),
            ],
            options={
                'ordering': ('-id',),
            },
        ),
    ]
